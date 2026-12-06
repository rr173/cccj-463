# This file is part of Radicale - CalDAV and CardDAV server
# Copyright © 2026 Radicale contributors
#
# This library is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Radicale.  If not, see <http://www.gnu.org/licenses/>.

"""Server-side meeting invitations backed by ordinary local calendars.

The module owns:

* the persisted meeting state (summary, UTC start/end, attendee answers and
  meeting version),
* the per-account ``VEVENT`` copies written into configured
  ``multifilesystem`` calendars,
* a write-ahead journal that makes meeting state and calendar copies commit
  together even if the process is interrupted.

Every public state-changing method must be called while the caller holds the
storage write lock.  The WSGI adapter in :mod:`radicale.app.meetings` does
that for create, update, cancel and attendee replies.
"""

from __future__ import annotations

import binascii
import contextlib
import datetime
import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass, field
from hashlib import sha256
from typing import (Any, Dict, Iterable, Iterator, List, Mapping, Optional,
                    Sequence, Set, Tuple)

import vobject
import vobject.base
from zoneinfo import ZoneInfo

from radicale import config, pathutils, storage, types
from radicale.item import Item, read_components
from radicale.log import logger

MEETING_PROPERTY = "X-RADICALE-MEETING"
MEETING_VERSION_PROPERTY = "X-RADICALE-MEETING-VERSION"
MEETING_ID_PROPERTY = "X-RADICALE-MEETING-ID"
MEETING_ORGANIZER_PROPERTY = "X-RADICALE-MEETING-ORGANIZER"

# Marker value used to recognize Radicale-owned meeting copies.
COPY_MARKER = "1"
MEETING_UID_PREFIX = "radicale-meeting-"

MEETING_STATE_VERSION = 1
JOURNAL_VERSION = 1

STATUS_ACTIVE = "active"
STATUS_CANCELLED = "cancelled"

PARTSTAT_NEEDS_ACTION = "NEEDS-ACTION"
PARTSTAT_ACCEPTED = "ACCEPTED"
PARTSTAT_DECLINED = "DECLINED"

PARTSTAT_REPLIES = (PARTSTAT_ACCEPTED, PARTSTAT_DECLINED)
COPY_PARTSTATS = (PARTSTAT_NEEDS_ACTION, PARTSTAT_ACCEPTED)

_DT_FORMAT = "%Y%m%dT%H%M%SZ"
_MARKER_RE = re.compile(r"(?im)^X-RADICALE-MEETING:1\r?$")
_MARKER_SEARCH_RE = re.compile(r"(?i)X-RADICALE-MEETING")
_MEETING_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_COPY_HREF_RE = re.compile(r"^[0-9a-f]{32}\.ics$")

UTC = ZoneInfo("UTC")


class MeetingError(ValueError):
    """Base class for meeting request errors carrying an HTTP status."""

    status = 400
    tag = "meeting-invalid-request"

    def __init__(self, message: str) -> None:
        super().__init__(message)


class MeetingInvalidRequest(MeetingError):
    status = 400
    tag = "meeting-invalid-request"


class MeetingInvalidAttendee(MeetingInvalidRequest):
    tag = "meeting-invalid-attendee"


class MeetingConflict(MeetingError):
    status = 409
    tag = "meeting-conflict"


class MeetingVersionConflict(MeetingConflict):
    tag = "meeting-version-conflict"


class MeetingRejected(MeetingError):
    status = 409
    tag = "meeting-rejected"


class MeetingVersionRejected(MeetingRejected):
    tag = "meeting-version-rejected"


class MeetingCancelled(MeetingRejected):
    tag = "meeting-cancelled"


class MeetingRemoved(MeetingRejected):
    tag = "meeting-attendee-removed"


class MeetingCalendarUnavailable(MeetingError):
    status = 409
    tag = "meeting-calendar-unavailable"


class MeetingNotAllowed(MeetingError):
    status = 403
    tag = "meeting-not-allowed"


class MeetingNotFound(MeetingError):
    status = 404
    tag = "meeting-not-found"


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(UTC)


def _format_utc(value: datetime.datetime) -> str:
    return value.astimezone(UTC).strftime(_DT_FORMAT)


def parse_utc_timestamp(value: Any) -> datetime.datetime:
    """Parse a strict single-instant ``YYYYMMDDTHHMMSSZ`` timestamp."""
    if not isinstance(value, str) or len(value) != len("20260101T000000Z"):
        raise MeetingInvalidRequest(
            "UTC timestamp must have the form YYYYMMDDTHHMMSSZ")
    if not value.endswith("Z") or "T" not in value:
        raise MeetingInvalidRequest(
            "UTC timestamp must have the form YYYYMMDDTHHMMSSZ")
    try:
        parsed = datetime.datetime.strptime(value, _DT_FORMAT)
    except ValueError as e:
        raise MeetingInvalidRequest(
            "Invalid UTC timestamp: %r" % value) from e
    return parsed.replace(tzinfo=UTC)


def _meeting_id() -> str:
    return binascii.hexlify(os.urandom(16)).decode("ascii")


def _meeting_href(meeting_id: str) -> str:
    return "%s.ics" % meeting_id


def _meeting_uid(meeting_id: str) -> str:
    return MEETING_UID_PREFIX + meeting_id


def _normalize_account(account: Any) -> str:
    if not isinstance(account, str):
        raise MeetingInvalidAttendee("Account name must be a string")
    account = account.strip()
    if not account:
        raise MeetingInvalidAttendee("Account name must not be empty")
    if not pathutils.is_safe_path_component(account):
        raise MeetingInvalidAttendee("Unsafe account name: %r" % account)
    return account


def _account_email(account: str) -> str:
    return "mailto:%s@radicale.local" % account


def _content_line_value(component: vobject.base.Component,
                        name: str) -> str:
    lines = component.contents.get(name.lower())
    if not lines:
        return ""
    return (lines[0].value or "").strip()


def _event_component(item: Item) -> Optional[vobject.base.Component]:
    try:
        vobject_item = item.vobject_item
    except Exception:
        return None
    if getattr(vobject_item, "name", "") != "VCALENDAR":
        return None
    events = getattr(vobject_item, "vevent_list", None)
    if events is None or len(events) != 1:
        return None
    return events[0]


def item_is_meeting_copy(item: Item) -> bool:
    """Return whether ``item`` is a Radicale-owned meeting copy."""
    event = _event_component(item)
    if event is not None:
        if _content_line_value(event, MEETING_PROPERTY) == COPY_MARKER:
            return True
        if _content_line_value(event, MEETING_ID_PROPERTY):
            return True
    with contextlib.suppress(Exception):
        return bool(_MARKER_RE.search(item.serialize()))
    return False


def _text_has_meeting_marker(text: str) -> bool:
    return bool(_MARKER_RE.search(text))


@dataclass
class AttendeeState:
    account: str
    partstat: str = PARTSTAT_NEEDS_ACTION
    joined_version: int = 1
    answered_version: Optional[int] = None
    removed: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "account": self.account,
            "partstat": self.partstat,
            "joined_version": self.joined_version,
            "answered_version": self.answered_version,
            "removed": self.removed,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "AttendeeState":
        account = _normalize_account(payload.get("account", ""))
        partstat = str(payload.get("partstat", PARTSTAT_NEEDS_ACTION))
        if partstat not in (PARTSTAT_NEEDS_ACTION,) + PARTSTAT_REPLIES:
            raise ValueError("Invalid persisted partstat: %r" % partstat)
        answered_version = payload.get("answered_version")
        return cls(
            account=account,
            partstat=partstat,
            joined_version=int(payload.get("joined_version", 1)),
            answered_version=(int(answered_version)
                              if answered_version is not None else None),
            removed=bool(payload.get("removed", False)),
        )


@dataclass
class Meeting:
    id: str
    organizer: str
    summary: str
    start: datetime.datetime
    end: datetime.datetime
    status: str
    version: int
    created: str
    modified: str
    attendees: Dict[str, AttendeeState] = field(default_factory=dict)
    request_keys: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    @property
    def active(self) -> bool:
        return self.status == STATUS_ACTIVE

    def invited_accounts(self) -> List[str]:
        return [account for account, state in self.attendees.items()
                if not state.removed]

    def copy_holding_accounts(self) -> List[str]:
        return [account for account, state in self.attendees.items()
                if not state.removed and state.partstat in COPY_PARTSTATS]

    def duplicate(self) -> "Meeting":
        return Meeting.from_dict(self.to_dict())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "organizer": self.organizer,
            "summary": self.summary,
            "start": _format_utc(self.start),
            "end": _format_utc(self.end),
            "status": self.status,
            "version": self.version,
            "created": self.created,
            "modified": self.modified,
            "attendees": {account: state.to_dict()
                          for account, state in self.attendees.items()},
            "request_keys": self.request_keys,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "Meeting":
        status = str(payload.get("status", STATUS_ACTIVE))
        if status not in (STATUS_ACTIVE, STATUS_CANCELLED):
            raise ValueError("Invalid persisted meeting status: %r" %
                             status)
        attendees_payload = payload.get("attendees") or {}
        if not isinstance(attendees_payload, dict):
            raise ValueError("Invalid persisted attendee map")
        attendees: Dict[str, AttendeeState] = {}
        for account, state_payload in attendees_payload.items():
            state = AttendeeState.from_dict(state_payload)
            if state.account != account:
                raise ValueError("Persisted attendee key mismatch")
            attendees[account] = state
        request_keys = payload.get("request_keys") or {}
        if not isinstance(request_keys, dict):
            raise ValueError("Invalid persisted request keys")
        return cls(
            id=str(payload["id"]),
            organizer=str(payload["organizer"]),
            summary=str(payload["summary"]),
            start=parse_utc_timestamp(payload["start"]),
            end=parse_utc_timestamp(payload["end"]),
            status=status,
            version=int(payload["version"]),
            created=str(payload.get("created", "")),
            modified=str(payload.get("modified", "")),
            attendees=attendees,
            request_keys=dict(request_keys),
        )


def _invite_content(summary: str, start: datetime.datetime,
                    end: datetime.datetime,
                    attendees: Sequence[str]) -> str:
    payload = {
        "summary": summary,
        "start": _format_utc(start),
        "end": _format_utc(end),
        "attendees": sorted(attendees),
    }
    return sha256(json.dumps(payload, sort_keys=True,
                             separators=(",", ":")).encode()).hexdigest()


def _validate_summary(summary: Any) -> str:
    if not isinstance(summary, str):
        raise MeetingInvalidRequest("summary must be a string")
    summary = summary.strip()
    if not summary:
        raise MeetingInvalidRequest("summary must not be empty")
    return summary


def _validate_times(start_value: Any, end_value: Any
                    ) -> Tuple[datetime.datetime, datetime.datetime]:
    start = parse_utc_timestamp(start_value)
    end = parse_utc_timestamp(end_value)
    if end <= start:
        raise MeetingInvalidRequest("end must be after start")
    return start, end


def _validate_attendees_payload(attendees: Any) -> List[str]:
    if not isinstance(attendees, list):
        raise MeetingInvalidAttendee("attendees must be a list of accounts")
    normalized: List[str] = []
    for account in attendees:
        normalized_account = _normalize_account(account)
        if normalized_account in normalized:
            raise MeetingInvalidAttendee(
                "Duplicate attendee: %r" % normalized_account)
        normalized.append(normalized_account)
    return normalized


class MeetingManager:
    """Owns persisted meetings and their copies in physical calendars."""

    def __init__(self, configuration: config.Configuration,
                 storage_: storage.BaseStorage) -> None:
        self.configuration = configuration
        self.storage = storage_
        raw_calendars = configuration.get("meetings", "calendars") or {}
        collisions = self._calendar_collision(raw_calendars)
        self.calendars: Dict[str, str] = {
            str(account): str(calendar)
            for account, calendar in raw_calendars.items()
            if str(calendar) not in collisions}
        state_folder = configuration.get("meetings", "state_folder")
        if not state_folder:
            state_folder = os.path.join(
                getattr(storage_, "_filesystem_folder",
                        configuration.get("storage", "filesystem_folder")),
                ".Radicale.meetings")
        self.state_folder = state_folder
        self._meetings_folder = os.path.join(state_folder, "meetings")
        self._journal_folder = os.path.join(state_folder, "journal")
        self._write_lock = threading.RLock()
        if self.calendars:
            logger.info("Meeting calendars configured for %d accounts: %s",
                        len(self.calendars), ", ".join(sorted(self.calendars)))
        self._recover()

    @staticmethod
    def _calendar_collision(raw_calendars: Mapping[str, str]
                            ) -> Set[str]:
        """Return calendars that would be shared by several accounts."""
        counts: Dict[str, int] = {}
        for calendar in raw_calendars.values():
            counts[str(calendar)] = counts.get(str(calendar), 0) + 1
        collisions = {calendar for calendar, count in counts.items()
                      if count > 1}
        for calendar in sorted(collisions):
            logger.warning(
                "Meeting calendar %r is configured for several accounts; "
                "accounts sharing one calendar cannot receive separate "
                "copies and are disabled", calendar)
        return collisions    # ------------------------------------------------------------------
    # Configuration and path helpers

    @property
    def configured(self) -> bool:
        return bool(self.calendars)

    def match(self, path: str) -> bool:
        return path == "/.meetings" or path.startswith("/.meetings/")

    def account_calendar(self, account: str) -> Optional[str]:
        return self.calendars.get(account)

    def calendar_for_path(self, path: str) -> Optional[str]:
        """Return the configured calendar that contains ``path``."""
        key = pathutils.strip_path(path)
        for calendar in self.calendars.values():
            if key == calendar or key.startswith(calendar + "/"):
                return calendar
        return None

    def path_is_reserved(self, path: str) -> bool:
        """Check whether ``path`` is a reserved meeting copy address."""
        calendar = self.calendar_for_path(path)
        if calendar is None:
            return False
        name = pathutils.strip_path(path)[len(calendar):].lstrip("/")
        return "/" not in name and bool(_COPY_HREF_RE.fullmatch(name))

    @staticmethod
    def content_has_meeting_marker(content: str) -> bool:
        """Check arbitrary calendar text for Radicale meeting markers."""
        return bool(_MARKER_SEARCH_RE.search(content))

    def destination_is_protected(self, path: str) -> bool:
        return self.path_is_reserved(path)

    def item_is_protected(self, item: types.CollectionOrItem) -> bool:
        if isinstance(item, storage.BaseCollection):
            return self.collection_is_protected(item)
        if not item.collection or not item.href:
            return False
        if item_is_meeting_copy(item):
            return True
        return self.path_is_reserved(pathutils.unstrip_path(
            item.collection.path + "/" + item.href))

    def collection_is_protected(self, collection: storage.BaseCollection) -> bool:
        """Check whether a collection's subtree holds meeting copies.

        The check also inspects configured descendant calendars, because
        replacing or deleting an ancestor collection (for example a
        principal) would remove those calendars and their copies.
        """
        if not self.configured:
            return False
        key = collection.path.strip("/")
        candidates = sorted(
            {calendar for calendar in self.calendars.values()
             if calendar == key or calendar.startswith(key + "/")})
        for calendar in candidates:
            try:
                target = self._collection(calendar)
            except MeetingError:
                continue
            if self._collection_holds_copies(target):
                return True
        return False

    def _collection_holds_copies(self,
                                 collection: storage.BaseCollection) -> bool:
        hrefs: Iterable[str] = getattr(collection, "_list", lambda: [])()
        for href in hrefs:
            if _COPY_HREF_RE.fullmatch(href):
                return True
        try:
            for item in collection.get_all():
                if item_is_meeting_copy(item):
                    return True
        except Exception:
            logger.warning("Failed to scan collection %r for meeting copies",
                           collection.path, exc_info=True)
            # Fail closed: an unscannable collection may hold copies.
            return True
        return False

    # ------------------------------------------------------------------
    # Persistence helpers

    def _atomic_write_json(self, path: str, payload: Mapping[str, Any]) -> None:
        parent = os.path.dirname(path)
        with self._write_lock:
            os.makedirs(parent, exist_ok=True)
            fd, temporary_name = tempfile.mkstemp(
                prefix=".Radicale.tmp-", suffix=".tmp", dir=parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, sort_keys=True,
                              separators=(",", ":"))
                    handle.write("\n")
                    handle.flush()
                    with contextlib.suppress(OSError):
                        os.fsync(handle.fileno())
                os.replace(temporary_name, path)
                self._sync_directory(parent)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(temporary_name)
                raise

    @staticmethod
    def _sync_directory(path: str) -> None:
        with contextlib.suppress(OSError):
            fd = os.open(path, os.O_RDONLY)
            try:
                with contextlib.suppress(OSError):
                    os.fsync(fd)
            finally:
                os.close(fd)

    def _state_path(self, meeting_id: str) -> str:
        if not _MEETING_ID_RE.fullmatch(meeting_id):
            raise MeetingNotFound("Invalid meeting id")
        return os.path.join(self._meetings_folder, meeting_id + ".json")

    def _journal_path(self, meeting_id: str) -> str:
        if not _MEETING_ID_RE.fullmatch(meeting_id):
            raise MeetingNotFound("Invalid meeting id")
        return os.path.join(self._journal_folder, meeting_id + ".json")

    def _write_state(self, meeting: Meeting) -> None:
        self._atomic_write_json(self._state_path(meeting.id), {
            "version": MEETING_STATE_VERSION,
            "meeting": meeting.to_dict(),
        })

    def load_meeting(self, meeting_id: str) -> Meeting:
        path = self._state_path(meeting_id)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except FileNotFoundError as e:
            raise MeetingNotFound("Meeting not found: %r" % meeting_id) from e
        except (OSError, json.JSONDecodeError) as e:
            raise MeetingRejected("Meeting state cannot be read") from e
        if not isinstance(payload, dict) or payload.get("version") != \
                MEETING_STATE_VERSION:
            raise MeetingRejected("Meeting state is invalid")
        meeting_payload = payload.get("meeting")
        if not isinstance(meeting_payload, dict):
            raise MeetingRejected("Meeting state is invalid")
        meeting = Meeting.from_dict(meeting_payload)
        if meeting.id != meeting_id:
            raise MeetingRejected("Meeting state identity mismatch")
        return meeting

    def list_meetings(self) -> Iterator[Meeting]:
        with contextlib.suppress(FileNotFoundError):
            for entry in os.scandir(self._meetings_folder):
                if not entry.is_file() or not entry.name.endswith(".json"):
                    continue
                meeting_id = entry.name[:-len(".json")]
                if not _MEETING_ID_RE.fullmatch(meeting_id):
                    continue
                try:
                    yield self.load_meeting(meeting_id)
                except MeetingError:
                    logger.warning("Skipping unreadable meeting state %r",
                                   entry.name, exc_info=True)

    def _find_request_key(self, organizer: str,
                          request_key: str) -> Optional[Tuple[Meeting, str]]:
        for meeting in self.list_meetings():
            record = meeting.request_keys.get(request_key)
            if not isinstance(record, dict):
                continue
            if meeting.organizer != organizer:
                continue
            content = str(record.get("content") or "")
            return meeting, content
        return None

    # ------------------------------------------------------------------
    # Calendar and copy handling

    def _collection(self, calendar: str) -> storage.BaseCollection:
        path = pathutils.unstrip_path(calendar, True)
        try:
            collection = next(iter(self.storage.discover(path)), None)
        except Exception as e:
            raise MeetingCalendarUnavailable(
                "Calendar %r cannot be opened: %s" % (calendar, e)) from e
        if not isinstance(collection, storage.BaseCollection):
            raise MeetingCalendarUnavailable(
                "Calendar %r does not exist" % calendar)
        if collection.tag != "VCALENDAR":
            raise MeetingCalendarUnavailable(
                "Calendar %r is not a VCALENDAR collection" % calendar)
        return collection

    def _collections_for(self, accounts: Iterable[str]
                         ) -> Dict[str, storage.BaseCollection]:
        collections: Dict[str, storage.BaseCollection] = {}
        for account in accounts:
            calendar = self.account_calendar(account)
            if calendar is None:
                raise MeetingCalendarUnavailable(
                    "No meeting calendar configured for account %r" % account)
            collections[account] = self._collection(calendar)
        return collections

    def _href_available(self, meeting_id: str,
                        collections: Iterable[storage.BaseCollection]) -> bool:
        href = _meeting_href(meeting_id)
        uid = _meeting_uid(meeting_id)
        for collection in collections:
            for name, item in collection.get_multi([href]):
                if item is not None:
                    return False
                if name != href:
                    # Unusable resource names can never be written safely.
                    return False
            with contextlib.suppress(Exception):
                if collection.has_uid(uid):
                    return False
        return True

    def _new_meeting_id(self,
                        collections: Sequence[storage.BaseCollection]) -> str:
        for _ in range(100):
            candidate = _meeting_id()
            if self._href_available(candidate, collections):
                return candidate
        raise MeetingCalendarUnavailable(
            "No free meeting resource address available")

    def _render_copy(self, meeting: Meeting, account: str,
                     organizer_view: bool) -> str:
        # DTSTAMP is derived from the meeting's last modification time, so
        # receipts rendered from the same persisted state are byte-identical.
        # This lets :meth:`_apply_copy_ops` skip untouched copies instead of
        # producing spurious client-side sync changes.
        stamp = parse_utc_timestamp(meeting.modified)
        calendar = vobject.iCalendar()
        event = calendar.add("vevent")
        event.add("uid").value = _meeting_uid(meeting.id)
        event.add("dtstamp").value = stamp
        event.add("dtstart").value = meeting.start
        event.add("dtend").value = meeting.end
        event.add("summary").value = meeting.summary
        event.add("sequence").value = str(meeting.version)
        event.add("status").value = "CONFIRMED"
        event.add("transp").value = "OPAQUE"
        event.add("x-radicale-meeting").value = COPY_MARKER
        event.add("x-radicale-meeting-id").value = meeting.id
        event.add("x-radicale-meeting-organizer").value = meeting.organizer
        event.add("x-radicale-meeting-version").value = str(meeting.version)
        organizer = event.add("organizer")
        organizer.value = _account_email(meeting.organizer)
        organizer.params["CN"] = [meeting.organizer]
        # An attendee's own copy only lists that attendee, with its own
        # participation status and without any influence parameters.
        attendee_accounts: Sequence[str] = (
            meeting.invited_accounts() if organizer_view else [account])
        for invitee in attendee_accounts:
            state = meeting.attendees[invitee]
            attendee = event.add("attendee")
            attendee.value = _account_email(invitee)
            attendee.params["CN"] = [invitee]
            attendee.params["ROLE"] = ["REQ-PARTICIPANT"]
            attendee.params["PARTSTAT"] = [state.partstat]
            if state.partstat == PARTSTAT_NEEDS_ACTION:
                attendee.params["RSVP"] = ["TRUE"]
        return calendar.serialize()

    def _copy_ops(self, meeting: Meeting
                  ) -> Dict[str, List[Dict[str, Any]]]:
        """Build the complete desired copy state for ``meeting``."""
        ops: Dict[str, List[Dict[str, Any]]] = {}
        href = _meeting_href(meeting.id)

        organizer_calendar = self.account_calendar(meeting.organizer)
        if organizer_calendar is not None:
            if meeting.active:
                ops.setdefault(organizer_calendar, []).append({
                    "href": href,
                    "text": self._render_copy(
                        meeting, meeting.organizer, organizer_view=True),
                })
            else:
                ops.setdefault(organizer_calendar, []).append({
                    "href": href, "delete": True})

        for account, state in meeting.attendees.items():
            calendar = self.account_calendar(account)
            if calendar is None or calendar == organizer_calendar:
                continue
            keep = (meeting.active and not state.removed and
                    state.partstat in COPY_PARTSTATS)
            if keep:
                ops.setdefault(calendar, []).append({
                    "href": href,
                    "text": self._render_copy(
                        meeting, account, organizer_view=False),
                })
            else:
                # Removed or declined: remove any existing copy.  Deleting
                # an absent href is a no-op.
                ops.setdefault(calendar, []).append({
                    "href": href, "delete": True})
        return ops

    def _apply_copy_ops(
            self, ops: Mapping[str, Sequence[Mapping[str, Any]]]) -> None:
        for calendar, operations in ops.items():
            try:
                collection = self._collection(calendar)
            except MeetingCalendarUnavailable:
                if all(operation.get("delete") for operation in operations):
                    # A missing calendar cannot hold a copy, so removals
                    # are already satisfied.
                    logger.warning(
                        "Meeting calendar %r is unavailable; skipping copy "
                        "removal", calendar)
                    continue
                raise
            for operation in operations:
                href = str(operation["href"])
                if not pathutils.is_safe_filesystem_path_component(href):
                    raise MeetingRejected(
                        "Unsafe meeting resource name: %r" % href)
                if operation.get("delete"):
                    try:
                        collection.delete(href)
                    except storage.ComponentNotFoundError:
                        pass
                    except FileNotFoundError:
                        pass
                    continue
                text = str(operation["text"])
                components = read_components(text)
                if len(components) != 1:
                    raise MeetingRejected(
                        "Generated meeting copy is not a single component")
                item = Item(collection=collection,
                            vobject_item=components[0])
                existing = collection.get_multi([href])
                existing_item = next(
                    (found for name, found in existing if name == href), None)
                if existing_item is not None and \
                        existing_item.serialize() == item.serialize():
                    # Nothing changed for this account: leave the copy and
                    # its history untouched so no sync delta is produced.
                    continue
                collection.upload(href, item)

    def _commit(self, meeting: Meeting) -> None:
        """Atomically commit state and copies using a write-ahead journal."""
        ops = self._copy_ops(meeting)
        journal = {
            "version": JOURNAL_VERSION,
            "meeting_id": meeting.id,
            "meeting": meeting.to_dict(),
            "copies": ops,
        }
        journal_path = self._journal_path(meeting.id)
        self._atomic_write_json(journal_path, journal)
        self._write_state(meeting)
        self._apply_copy_ops(ops)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(journal_path)
        self._sync_directory(self._journal_folder)

    def _apply_journal(self, payload: Mapping[str, Any]) -> None:
        meeting_payload = payload.get("meeting")
        copies = payload.get("copies")
        if not isinstance(meeting_payload, dict) or not isinstance(
                copies, dict):
            raise ValueError("Invalid meeting journal")
        meeting = Meeting.from_dict(meeting_payload)
        self._write_state(meeting)
        self._apply_copy_ops(copies)

    def _recover(self) -> None:
        try:
            entries = list(os.scandir(self._journal_folder))
        except FileNotFoundError:
            return
        if not entries:
            return
        with self.storage.acquire_lock("w", "", request="MEETINGS-RECOVER"):
            for entry in entries:
                if not entry.is_file() or not entry.name.endswith(".json"):
                    continue
                meeting_id = entry.name[:-len(".json")]
                if not _MEETING_ID_RE.fullmatch(meeting_id):
                    continue
                path = os.path.join(self._journal_folder, entry.name)
                try:
                    with open(path, "r", encoding="utf-8") as handle:
                        payload = json.load(handle)
                    if not isinstance(payload, dict) or \
                            payload.get("version") != JOURNAL_VERSION:
                        raise ValueError("Invalid meeting journal version")
                    self._apply_journal(payload)
                except Exception:
                    logger.error(
                        "Failed to recover meeting journal %r",
                        entry.name, exc_info=True)
                    continue
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(path)
                logger.info("Recovered interrupted meeting operation %r",
                            entry.name)

    # ------------------------------------------------------------------
    # Validation helpers

    def _validate_participant(self, account: str) -> str:
        account = _normalize_account(account)
        if account not in self.calendars:
            raise MeetingInvalidAttendee(
                "Account %r has no configured meeting calendar" % account)
        return account

    def _validate_invitees(self, organizer: str,
                           invitees: Sequence[str]) -> List[str]:
        result = []
        for account in invitees:
            if account == organizer:
                raise MeetingInvalidAttendee(
                    "Organizer must not be invited as an attendee")
            result.append(self._validate_participant(account))
        return result

    # ------------------------------------------------------------------
    # State-changing operations (caller holds the storage write lock)

    def create(self, organizer: str, request_key: str, summary: Any,
               start_value: Any, end_value: Any,
               invitees: Any) -> Tuple[Meeting, bool]:
        organizer = self._validate_participant(organizer)
        if not isinstance(request_key, str) or not request_key.strip():
            raise MeetingInvalidRequest("request_key must not be empty")
        request_key = request_key.strip()
        summary = _validate_summary(summary)
        start, end = _validate_times(start_value, end_value)
        accounts = self._validate_invitees(
            organizer, _validate_attendees_payload(invitees))
        content_hash = _invite_content(summary, start, end, accounts)

        previous = self._find_request_key(organizer, request_key)
        if previous is not None:
            meeting, stored_hash = previous
            if stored_hash != content_hash:
                raise MeetingConflict(
                    "Request key %r was already used with different content" %
                    request_key)
            return meeting, False

        collections = self._collections_for([organizer] + accounts)
        meeting_id = self._new_meeting_id(list(collections.values()))
        now = _format_utc(_utcnow())
        meeting = Meeting(
            id=meeting_id,
            organizer=organizer,
            summary=summary,
            start=start,
            end=end,
            status=STATUS_ACTIVE,
            version=1,
            created=now,
            modified=now,
            attendees={account: AttendeeState(
                account=account, partstat=PARTSTAT_NEEDS_ACTION,
                joined_version=1) for account in accounts},
            request_keys={request_key: {"content": content_hash}},
        )
        self._commit(meeting)
        return meeting, True

    def update(self, organizer: str, meeting_id: str, version: Any,
               summary: Any, start_value: Any, end_value: Any,
               invitees: Any) -> Meeting:
        organizer = self._validate_participant(organizer)
        stored = self.load_meeting(meeting_id)
        if stored.organizer != organizer:
            raise MeetingNotAllowed("Only the organizer may modify a meeting")
        if not stored.active:
            raise MeetingCancelled("A cancelled meeting cannot be modified")
        expected_version = self._validate_version(version, stored)
        summary = _validate_summary(summary)
        start, end = _validate_times(start_value, end_value)
        accounts = self._validate_invitees(
            organizer, _validate_attendees_payload(invitees))
        time_changed = start != stored.start or end != stored.end

        meeting = stored.duplicate()
        meeting.version = expected_version + 1
        meeting.modified = _format_utc(_utcnow())
        meeting.summary = summary
        meeting.start = start
        meeting.end = end

        submitted = set(accounts)
        for account, state in meeting.attendees.items():
            if account in submitted:
                if state.removed:
                    state.removed = False
                    state.partstat = PARTSTAT_NEEDS_ACTION
                    state.answered_version = None
                    state.joined_version = meeting.version
                elif time_changed:
                    state.partstat = PARTSTAT_NEEDS_ACTION
                    state.answered_version = None
            else:
                state.removed = True
        for account in accounts:
            if account not in meeting.attendees:
                meeting.attendees[account] = AttendeeState(
                    account=account, partstat=PARTSTAT_NEEDS_ACTION,
                    joined_version=meeting.version)

        # Only accounts that currently hold a copy or will hold one (plus
        # any calendar where an old copy must be deleted) need to be usable.
        required = {organizer}
        required.update(stored.copy_holding_accounts())
        required.update(meeting.copy_holding_accounts())
        self._collections_for(required)

        self._commit(meeting)
        return meeting

    def cancel(self, organizer: str, meeting_id: str,
               version: Any) -> Meeting:
        organizer = self._validate_participant(organizer)
        stored = self.load_meeting(meeting_id)
        if stored.organizer != organizer:
            raise MeetingNotAllowed("Only the organizer may cancel a meeting")
        if not stored.active:
            raise MeetingCancelled("Meeting is already cancelled")
        expected_version = self._validate_version(version, stored)
        # Only accounts that currently hold a copy need a usable calendar.
        # Copy removals for vanished calendars are tolerated during apply.
        self._collections_for({organizer, *stored.copy_holding_accounts()})

        meeting = stored.duplicate()
        meeting.version = expected_version + 1
        meeting.modified = _format_utc(_utcnow())
        meeting.status = STATUS_CANCELLED
        self._commit(meeting)
        return meeting

    def reply(self, account: str, meeting_id: str, version: Any,
              partstat: Any) -> Tuple[Meeting, bool]:
        account = self._validate_participant(account)
        stored = self.load_meeting(meeting_id)
        if not stored.active:
            raise MeetingCancelled("Meeting is cancelled")
        state = stored.attendees.get(account)
        if state is None or state.removed:
            raise MeetingRemoved(
                "Account %r is not an invited attendee" % account)
        expected_version = self._validate_version(version, stored)
        if not isinstance(partstat, str) or partstat.strip().upper() not in \
                PARTSTAT_REPLIES:
            raise MeetingInvalidRequest(
                "partstat must be ACCEPTED or DECLINED")
        partstat = partstat.strip().upper()

        if state.partstat == partstat:
            # Identical reply: no state change and no calendar change.
            return stored, False

        self._collections_for({stored.organizer, account})
        meeting = stored.duplicate()
        meeting.modified = _format_utc(_utcnow())
        updated = meeting.attendees[account]
        updated.partstat = partstat
        updated.answered_version = expected_version
        self._commit(meeting)
        return meeting, True

    def _validate_version(self, version: Any, meeting: Meeting) -> int:
        if isinstance(version, bool) or not isinstance(version, int):
            raise MeetingInvalidRequest("version must be an integer")
        if version != meeting.version:
            raise MeetingVersionRejected(
                "Stale meeting version: %r != %r" %
                (version, meeting.version))
        return version

    # ------------------------------------------------------------------
    # Queries

    def _meeting_common(self, meeting: Meeting) -> Dict[str, Any]:
        return {
            "id": meeting.id,
            "version": meeting.version,
            "status": meeting.status,
            "organizer": meeting.organizer,
            "summary": meeting.summary,
            "start": _format_utc(meeting.start),
            "end": _format_utc(meeting.end),
            "created": meeting.created,
            "modified": meeting.modified,
        }

    def view_for(self, user: str, meeting_id: str) -> Dict[str, Any]:
        meeting = self.load_meeting(meeting_id)
        if meeting.organizer == user:
            view = self._meeting_common(meeting)
            view["role"] = "organizer"
            view["attendees"] = [
                {
                    "account": account,
                    "partstat": state.partstat,
                    "removed": state.removed,
                }
                for account, state in meeting.attendees.items()
            ]
            return view
        state = meeting.attendees.get(user)
        if state is None or state.removed:
            raise MeetingNotFound("Meeting not found")
        view = self._meeting_common(meeting)
        view["role"] = "attendee"
        view["attendee"] = {
            "account": user,
            "partstat": state.partstat,
            "removed": False,
        }
        view["attendees"] = list(meeting.invited_accounts())
        return view

    def list_for(self, user: str) -> Dict[str, Any]:
        meetings = []
        for meeting in self.list_meetings():
            if meeting.organizer == user:
                view = self._meeting_common(meeting)
                view["role"] = "organizer"
                view["attendee_count"] = len(meeting.invited_accounts())
            else:
                state = meeting.attendees.get(user)
                if state is None or state.removed:
                    continue
                view = self._meeting_common(meeting)
                view["role"] = "attendee"
                view["attendee"] = {
                    "account": user,
                    "partstat": state.partstat,
                    "removed": False,
                }
            meetings.append(view)
        meetings.sort(key=lambda item: (item["created"], item["id"]))
        return {"meetings": meetings}
