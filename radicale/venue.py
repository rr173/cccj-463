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

"""Theatre rehearsal-room booking and maintenance rearrangement.

Each configured room is one dedicated multifilesystem ``VCALENDAR``.  The
venue endpoint owns booking records and writes one ordinary ``VEVENT`` per
booking slot into the calendar of the room currently assigned to the whole
group.  Stage staff own maintenance entries through ordinary CalDAV
``PUT``/``MOVE``/``DELETE`` requests.

The solver implements the required rearrangement policy:

* bookings whose first slot has already started stay in their current room;
* all other active bookings may be assigned only to rooms in the caller's
  original preference list;
* a complete plan must avoid the new maintenance set and all other bookings;
* among complete plans it minimizes the number of moved bookings;
* ties are resolved lexicographically by acceptance order and the ordinal of
  the assigned room in each booking's original preference list.

Persistent state and calendar copies are committed through a write-ahead
journal.  Maintenance mutations are performed by the normal CalDAV handlers;
the manager preflights the prospective maintenance set before that mutation
and reconciles the booking arrangement immediately afterwards.  Startup
recovery replays journals and reconciles any maintenance change that was
committed before an interruption.
"""

from __future__ import annotations

import binascii
import contextlib
import datetime
import hashlib
import json
import os
import posixpath
import re
import tempfile
import threading
from typing import (Any, Dict, Iterable, List, Mapping, Optional, Sequence,
                    Set, Tuple)

import vobject
from zoneinfo import ZoneInfo

from radicale import config, pathutils, storage, types
from radicale.item import Item, read_components
from radicale.log import logger

VENUE_PREFIX = "/.venue"
STATE_VERSION = 1
JOURNAL_VERSION = 1

UTC = ZoneInfo("UTC")
DT_FORMAT = "%Y%m%dT%H%M%SZ"
BOOKING_ID_RE = re.compile(r"^[0-9a-f]{32}$")
BOOKING_HREF_RE = re.compile(
    r"^radicale-venue-booking-([0-9a-f]{32})-([0-9]+)\.ics$")
BOOKING_UID_PREFIX = "radicale-venue-booking-"

CATEGORY_PROPERTY = "X-RADICALE-VENUE-CATEGORY"
BOOKING_ID_PROPERTY = "X-RADICALE-VENUE-BOOKING-ID"
SLOT_PROPERTY = "X-RADICALE-VENUE-SLOT"
ROOM_PROPERTY = "X-RADICALE-VENUE-ROOM"
ACCOUNT_PROPERTY = "X-RADICALE-VENUE-ACCOUNT"
BOOKING_CATEGORY = "booking"

_BOOKING_MARKER_RE = re.compile(
    r"(?im)^%s\s*:\s*booking\s*$" % re.escape(CATEGORY_PROPERTY))
_UTC_LINE_RE = re.compile(r"^(\d{8}T\d{6}Z)$")
_ISO_UTC_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})$")


class VenueError(Exception):
    """Base class for venue errors carrying an HTTP status."""

    status = 400
    tag = "venue-error"

    def __init__(self, message: str) -> None:
        super().__init__(message)


class VenueInvalidRequest(VenueError):
    status = 400
    tag = "venue-invalid-request"


class VenueConflict(VenueError):
    status = 409
    tag = "venue-conflict"


class VenueRequestKeyConflict(VenueConflict):
    tag = "venue-request-key-conflict"


class VenueNoRoom(VenueConflict):
    tag = "venue-no-room"


class VenueProtected(VenueError):
    status = 403
    tag = "venue-managed-resource"


class VenueNotFound(VenueError):
    status = 404
    tag = "venue-not-found"


class VenueNotOwner(VenueNotFound):
    tag = "venue-not-owner"


class VenueCancelTooLate(VenueConflict):
    tag = "venue-cancel-too-late"


class VenueCalendarUnavailable(VenueError):
    status = 409
    tag = "venue-calendar-unavailable"


# ---------------------------------------------------------------------------
# Time and payload helpers
# ---------------------------------------------------------------------------

def utcnow() -> datetime.datetime:
    return datetime.datetime.now(UTC)


def format_utc(value: datetime.datetime) -> str:
    return value.astimezone(UTC).strftime(DT_FORMAT)


def parse_utc_timestamp(value: Any, *, field: str = "timestamp") -> datetime.datetime:
    """Parse the strict UTC iCalendar form ``YYYYMMDDTHHMMSSZ``."""
    if isinstance(value, datetime.datetime):
        if value.tzinfo is None:
            raise VenueInvalidRequest("%s must be an explicit UTC time" % field)
        return value.astimezone(UTC).replace(microsecond=0)
    if not isinstance(value, str) or not value.strip():
        raise VenueInvalidRequest("%s must be a UTC timestamp" % field)
    text = value.strip()
    match = _UTC_LINE_RE.fullmatch(text)
    if match:
        try:
            return datetime.datetime.strptime(match.group(1), DT_FORMAT).replace(
                tzinfo=UTC)
        except ValueError as e:
            raise VenueInvalidRequest("Invalid UTC timestamp %r" % text) from e
    if _ISO_UTC_RE.fullmatch(text):
        try:
            normalized = text.replace("Z", "+00:00")
            parsed = datetime.datetime.fromisoformat(normalized)
        except ValueError as e:
            raise VenueInvalidRequest("Invalid UTC timestamp %r" % text) from e
        if parsed.tzinfo is None or parsed.microsecond:
            raise VenueInvalidRequest(
                "%s must use whole seconds and an explicit UTC offset" % field)
        return parsed.astimezone(UTC)
    raise VenueInvalidRequest(
        "%s must be YYYYMMDDTHHMMSSZ (or RFC 3339 UTC)" % field)


def parse_stored_utc_line(value: str, field: str) -> datetime.datetime:
    """Parse a DTSTART/DTEND property value from a venue calendar item."""
    if not isinstance(value, str) or not _UTC_LINE_RE.fullmatch(value.strip()):
        raise VenueInvalidRequest(
            "Venue calendar %s must be a single explicit UTC VEVENT time" %
            field)
    try:
        return datetime.datetime.strptime(value.strip(), DT_FORMAT).replace(
            tzinfo=UTC)
    except ValueError as e:
        raise VenueInvalidRequest("Invalid venue calendar %s: %r" %
                                  (field, value)) from e


def intervals_overlap(start_a: datetime.datetime, end_a: datetime.datetime,
                      start_b: datetime.datetime,
                      end_b: datetime.datetime) -> bool:
    """Half-open interval overlap: ``[start, end)``."""
    return start_a < end_b and start_b < end_a


def _normalize_account(account: Any) -> str:
    if not isinstance(account, str):
        raise VenueInvalidRequest("Account name must be a string")
    account = account.strip()
    if not account or not pathutils.is_safe_path_component(account):
        raise VenueInvalidRequest("Unsafe or empty account name: %r" % account)
    return account


def _validate_topic(topic: Any) -> str:
    if not isinstance(topic, str) or not topic.strip():
        raise VenueInvalidRequest("topic must be a non-empty string")
    topic = topic.strip()
    if len(topic) > 500:
        raise VenueInvalidRequest("topic must be at most 500 characters")
    return topic


def _slot_pair(raw_slot: Any, index: int) -> Tuple[Any, Any]:
    if isinstance(raw_slot, Mapping):
        start = raw_slot.get("start", raw_slot.get("from"))
        end = raw_slot.get("end", raw_slot.get("to"))
    elif isinstance(raw_slot, (list, tuple)) and len(raw_slot) == 2:
        start, end = raw_slot
    else:
        raise VenueInvalidRequest(
            "slots[%d] must be an object with start and end" % index)
    if start is None or end is None:
        raise VenueInvalidRequest(
            "slots[%d] requires both start and end" % index)
    return start, end


def validate_slots(value: Any, *, now: Optional[datetime.datetime] = None
                   ) -> List[Dict[str, str]]:
    """Validate and normalize a non-overlapping set of future UTC slots."""
    if not isinstance(value, list) or not value:
        raise VenueInvalidRequest("slots must be a non-empty list")
    current = now or utcnow()
    slots: List[Dict[str, str]] = []
    for index, raw_slot in enumerate(value):
        start_value, end_value = _slot_pair(raw_slot, index)
        start = parse_utc_timestamp(start_value, field="slots[%d].start" % index)
        end = parse_utc_timestamp(end_value, field="slots[%d].end" % index)
        if end <= start:
            raise VenueInvalidRequest(
                "slots[%d] end must be after start" % index)
        if start <= current:
            raise VenueInvalidRequest(
                "All reservation slots must be in the future")
        slots.append({"start": format_utc(start), "end": format_utc(end)})
    slots.sort(key=lambda item: item["start"])
    for index in range(1, len(slots)):
        previous_end = parse_utc_timestamp(slots[index - 1]["end"])
        current_start = parse_utc_timestamp(slots[index]["start"])
        if current_start < previous_end:
            raise VenueInvalidRequest(
                "Reservation slots must be mutually non-overlapping")
    return slots


def validate_preferences(value: Any, rooms: Mapping[str, str]) -> List[str]:
    if not isinstance(value, list) or not value:
        raise VenueInvalidRequest(
            "rooms must be a non-empty ordered list of configured room IDs")
    preferences: List[str] = []
    seen = set()
    for index, room_id in enumerate(value):
        if not isinstance(room_id, str) or not room_id.strip():
            raise VenueInvalidRequest("rooms[%d] must be a room ID" % index)
        room_id = room_id.strip()
        if room_id not in rooms:
            raise VenueInvalidRequest(
                "Unknown room ID in preferences: %r" % room_id)
        if room_id not in seen:
            preferences.append(room_id)
            seen.add(room_id)
    return preferences


def content_hash(topic: str, slots: Sequence[Mapping[str, str]],
                 preferences: Sequence[str]) -> str:
    payload = json.dumps(
        {"topic": topic, "slots": list(slots), "rooms": list(preferences)},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def new_booking_id() -> str:
    return binascii.hexlify(os.urandom(16)).decode("ascii")


def slot_href(booking_id: str, index: int) -> str:
    return "radicale-venue-booking-%s-%d.ics" % (booking_id, index)


def booking_uid(booking_id: str, index: int) -> str:
    return "%s%s-%d" % (BOOKING_UID_PREFIX, booking_id, index)


def unfold_ical_text(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\n[ \t]+", "", normalized)


def extract_ical_property(text: str, name: str) -> List[str]:
    unfolded = unfold_ical_text(text)
    values: List[str] = []
    for line in unfolded.split("\n"):
        if ":" not in line:
            continue
        property_part, value = line.split(":", 1)
        property_name = property_part.split(";", 1)[0].upper()
        if property_name == name.upper():
            values.append(value.strip())
    return values


def event_from_item(item: Item) -> Optional[vobject.base.Component]:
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


def property_value(component: vobject.base.Component, name: str) -> str:
    lines = component.contents.get(name.lower())
    if not lines:
        return ""
    value = lines[0].value
    if isinstance(value, datetime.datetime):
        return format_utc(value)
    return str(value or "").strip()


def item_is_booking_marker(item: Item) -> bool:
    event = event_from_item(item)
    if event is not None:
        category = property_value(event, CATEGORY_PROPERTY)
        booking_id = property_value(event, BOOKING_ID_PROPERTY)
        if category.lower() == BOOKING_CATEGORY or BOOKING_ID_RE.fullmatch(
                booking_id or ""):
            return True
    with contextlib.suppress(Exception):
        if _BOOKING_MARKER_RE.search(item.serialize()):
            return True
        if BOOKING_ID_PROPERTY in item.serialize():
            return True
    return False


def maintenance_interval_from_item(item: Item
                                   ) -> Tuple[datetime.datetime,
                                              datetime.datetime]:
    """Return the strict UTC interval of a direct CalDAV maintenance item."""
    event = event_from_item(item)
    if event is None:
        raise VenueInvalidRequest(
            "Venue calendar resources must contain exactly one VEVENT")
    text = item.serialize()
    starts = extract_ical_property(text, "DTSTART")
    ends = extract_ical_property(text, "DTEND")
    if len(starts) != 1 or len(ends) != 1:
        raise VenueInvalidRequest(
            "Venue VEVENT must have one explicit UTC DTSTART and DTEND")
    start = parse_stored_utc_line(starts[0], "DTSTART")
    end = parse_stored_utc_line(ends[0], "DTEND")
    if end <= start:
        raise VenueInvalidRequest("Venue VEVENT DTEND must be after DTSTART")
    return start, end


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------

class VenueManager:
    """Owns venue booking state and coordinates room calendar copies."""

    def __init__(self, configuration: config.Configuration,
                 storage_: storage.BaseStorage) -> None:
        self.configuration = configuration
        self.storage = storage_
        raw_rooms = configuration.get("venue", "rooms") or {}
        self.rooms: Dict[str, str] = {
            str(room_id): str(calendar_path)
            for room_id, calendar_path in raw_rooms.items()
        }
        self._validate_room_map()
        state_folder = configuration.get("venue", "state_folder")
        if not state_folder:
            state_folder = os.path.join(
                getattr(storage_, "_filesystem_folder",
                        configuration.get("storage", "filesystem_folder")),
                ".Radicale.venue")
        self.state_folder = str(state_folder)
        self.state_path = os.path.join(self.state_folder, "venue-state.json")
        self.journal_folder = os.path.join(self.state_folder, "journal")
        self._file_lock = threading.RLock()
        if self.rooms:
            logger.info("Venue rooms configured for %d calendars: %s",
                        len(self.rooms),
                        ", ".join("%s=%s" % (k, v)
                                  for k, v in self.rooms.items()))
        self._recover()

    @property
    def configured(self) -> bool:
        return bool(self.rooms)

    def match(self, path: str) -> bool:
        return path == VENUE_PREFIX or path.startswith(VENUE_PREFIX + "/")

    def _validate_room_map(self) -> None:
        seen_paths: Set[str] = set()
        for room_id, calendar_path in self.rooms.items():
            if not room_id or "/" in room_id or room_id in (".", ".."):
                raise RuntimeError("Invalid venue room ID: %r" % room_id)
            key = pathutils.strip_path(pathutils.sanitize_path(
                "/" + calendar_path.strip("/")))
            if not key or "/" not in key:
                raise RuntimeError(
                    "Venue room %r must map to a collection path below a "
                    "principal: %r" % (room_id, calendar_path))
            if key in seen_paths:
                raise RuntimeError(
                    "Duplicate venue calendar path %r for rooms %r" %
                    (key, list(self.rooms)))
            seen_paths.add(key)
            self.rooms[room_id] = key

    # ------------------------------------------------------------------
    # Path and resource classification
    # ------------------------------------------------------------------

    def room_for_path(self, path: str) -> Optional[str]:
        key = pathutils.strip_path(path)
        for room_id, calendar_path in self.rooms.items():
            if key == calendar_path or key.startswith(calendar_path + "/"):
                return room_id
        return None

    def is_venue_calendar_path(self, path: str) -> bool:
        return pathutils.strip_path(path) in set(self.rooms.values())

    def path_is_booking_address(self, path: str) -> bool:
        room_id = self.room_for_path(path)
        if room_id is None:
            return False
        return bool(BOOKING_HREF_RE.fullmatch(posixpath.basename(
            pathutils.strip_path(path))))

    def destination_is_protected(self, path: str) -> bool:
        return self.path_is_booking_address(path)

    def content_has_booking_marker(self, content: str) -> bool:
        if not content:
            return False
        return bool(_BOOKING_MARKER_RE.search(content) or
                    BOOKING_ID_PROPERTY in content.upper())

    def collection_is_protected(self, collection: storage.BaseCollection) -> bool:
        if not self.configured:
            return False
        key = collection.path.strip("/")
        for calendar_path in self.rooms.values():
            if (key == calendar_path or key.startswith(calendar_path + "/") or
                    calendar_path.startswith(key + "/")):
                return True
        return False

    def item_is_protected(self, item: types.CollectionOrItem) -> bool:
        if isinstance(item, storage.BaseCollection):
            return self.collection_is_protected(item)
        if not item.collection or not item.href:
            return item_is_booking_marker(item)
        collection_key = item.collection.path.strip("/")
        in_venue = any(
            collection_key == calendar or
            collection_key.startswith(calendar + "/")
            for calendar in self.rooms.values())
        if not in_venue:
            return False
        if self.path_is_booking_address(
                pathutils.unstrip_path(collection_key + "/" + item.href)):
            return True
        return item_is_booking_marker(item)

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _atomic_write_json(self, path: str, payload: Mapping[str, Any]) -> None:
        parent = os.path.dirname(path)
        with self._file_lock:
            os.makedirs(parent, exist_ok=True)
            fd, temporary_name = tempfile.mkstemp(
                prefix=".Radicale.venue-tmp-", suffix=".tmp", dir=parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, sort_keys=True,
                              separators=(",", ":"), ensure_ascii=False)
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

    def _default_state(self) -> Dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "sequence": 0,
            "revision": 0,
            "bookings": {},
            "request_keys": {},
            "maintenance_fingerprint": None,
        }

    def _load_state(self) -> Dict[str, Any]:
        try:
            with open(self.state_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except FileNotFoundError:
            return self._default_state()
        except (OSError, json.JSONDecodeError) as e:
            raise VenueError("Venue state cannot be read: %s" % e) from e
        if not isinstance(payload, dict) or payload.get("version") != \
                STATE_VERSION or not isinstance(payload.get("bookings"), dict):
            raise VenueError("Venue state is invalid")
        state = self._default_state()
        state.update(payload)
        state.setdefault("request_keys", {})
        return state

    def _commit(self, state: Mapping[str, Any],
                ops: Sequence[Mapping[str, Any]]) -> None:
        """Write state and calendar operations with a WAL journal."""
        transaction_id = new_booking_id()
        journal = {
            "version": JOURNAL_VERSION,
            "transaction_id": transaction_id,
            "state": state,
            "ops": list(ops),
        }
        journal_path = os.path.join(self.journal_folder,
                                    transaction_id + ".json")
        self._atomic_write_json(journal_path, journal)
        self._atomic_write_json(self.state_path, state)
        self._apply_ops(ops)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(journal_path)
        self._sync_directory(self.journal_folder)

    def _apply_journal(self, payload: Mapping[str, Any]) -> None:
        state = payload.get("state")
        ops = payload.get("ops")
        if not isinstance(state, dict) or not isinstance(ops, list):
            raise ValueError("Invalid venue journal")
        if state.get("version") != STATE_VERSION:
            raise ValueError("Unsupported venue state version")
        self._atomic_write_json(self.state_path, state)
        self._apply_ops(ops)

    def _recover(self) -> None:
        if not self.configured:
            return
        try:
            entries = list(os.scandir(self.journal_folder))
        except FileNotFoundError:
            entries = []
        with self.storage.acquire_lock("w", "", request="VENUE-RECOVER"):
            for entry in entries:
                if not entry.is_file() or not entry.name.endswith(".json"):
                    continue
                try:
                    with open(entry.path, "r", encoding="utf-8") as handle:
                        payload = json.load(handle)
                    if not isinstance(payload, dict) or payload.get(
                            "version") != JOURNAL_VERSION:
                        raise ValueError("Invalid venue journal version")
                    self._apply_journal(payload)
                except Exception:
                    logger.error("Failed to recover venue journal %r",
                                 entry.name, exc_info=True)
                    continue
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(entry.path)
                logger.info("Recovered interrupted venue operation %r",
                            entry.name)
            try:
                self._reconcile_after_recovery()
            except Exception:
                logger.error("Venue startup reconciliation failed",
                             exc_info=True)

    # ------------------------------------------------------------------
    # Calendar access and rendering
    # ------------------------------------------------------------------

    def _collection(self, calendar_path: str) -> storage.BaseCollection:
        path = pathutils.unstrip_path(calendar_path, True)
        try:
            collection = next(iter(self.storage.discover(path)), None)
        except Exception as e:
            raise VenueCalendarUnavailable(
                "Venue calendar %r cannot be opened: %s" %
                (calendar_path, e)) from e
        if not isinstance(collection, storage.BaseCollection):
            raise VenueCalendarUnavailable(
                "Venue calendar %r does not exist" % calendar_path)
        if collection.tag != "VCALENDAR":
            raise VenueCalendarUnavailable(
                "Venue calendar %r is not a VCALENDAR collection" %
                calendar_path)
        return collection

    def _render_slot_event(self, booking: Mapping[str, Any], index: int,
                           slot: Mapping[str, str], room_id: str) -> str:
        calendar = vobject.iCalendar()
        event = calendar.add("vevent")
        event.add("uid").value = booking_uid(str(booking["id"]), index)
        # Stable DTSTAMP makes unchanged renders byte-identical.
        stamp_value = booking.get("created_at") or format_utc(utcnow())
        event.add("dtstamp").value = parse_utc_timestamp(stamp_value,
                                                         field="created_at")
        event.add("dtstart").value = parse_utc_timestamp(slot["start"])
        event.add("dtend").value = parse_utc_timestamp(slot["end"])
        event.add("summary").value = str(booking["topic"])
        event.add("status").value = "CONFIRMED"
        event.add("transp").value = "OPAQUE"
        event.add("sequence").value = str(
            int(booking.get("move_count", 0)) + 1)
        event.add(CATEGORY_PROPERTY.lower()).value = BOOKING_CATEGORY
        event.add(BOOKING_ID_PROPERTY.lower()).value = str(booking["id"])
        event.add(SLOT_PROPERTY.lower()).value = str(index)
        event.add(ROOM_PROPERTY.lower()).value = room_id
        event.add(ACCOUNT_PROPERTY.lower()).value = str(booking["account"])
        return calendar.serialize()

    def _upload_op(self, calendar_path: str, href: str, text: str
                   ) -> Dict[str, Any]:
        return {"calendar": calendar_path, "href": href, "text": text}

    def _delete_op(self, calendar_path: str, href: str) -> Dict[str, Any]:
        return {"calendar": calendar_path, "href": href, "delete": True}

    def _booking_create_ops(self, booking: Mapping[str, Any],
                            room_id: str) -> List[Dict[str, Any]]:
        calendar_path = self.rooms[room_id]
        ops: List[Dict[str, Any]] = []
        for index, slot in enumerate(booking["slots"]):
            href = slot_href(str(booking["id"]), index)
            text = self._render_slot_event(booking, index, slot, room_id)
            ops.append(self._upload_op(calendar_path, href, text))
        return ops

    def _booking_move_ops(self, booking: Mapping[str, Any],
                          old_room_id: str, new_room_id: str
                          ) -> List[Dict[str, Any]]:
        old_calendar = self.rooms[old_room_id]
        new_calendar = self.rooms[new_room_id]
        ops: List[Dict[str, Any]] = []
        for index, slot in enumerate(booking["slots"]):
            href = slot_href(str(booking["id"]), index)
            ops.append(self._delete_op(old_calendar, href))
            text = self._render_slot_event(booking, index, slot, new_room_id)
            ops.append(self._upload_op(new_calendar, href, text))
        return ops

    def _booking_delete_ops(self, booking: Mapping[str, Any],
                            room_id: str) -> List[Dict[str, Any]]:
        calendar_path = self.rooms[room_id]
        return [
            self._delete_op(calendar_path, slot_href(str(booking["id"]), i))
            for i in range(len(booking["slots"]))
        ]

    def _apply_ops(self, ops: Sequence[Mapping[str, Any]]) -> None:
        grouped: Dict[str, List[Mapping[str, Any]]] = {}
        for operation in ops:
            grouped.setdefault(str(operation["calendar"]), []).append(operation)
        for calendar_path, operations in grouped.items():
            try:
                collection = self._collection(calendar_path)
            except VenueCalendarUnavailable:
                if all(operation.get("delete") for operation in operations):
                    logger.warning(
                        "Venue calendar %r unavailable; skipping removals",
                        calendar_path)
                    continue
                raise
            for operation in operations:
                href = str(operation["href"])
                if not pathutils.is_safe_filesystem_path_component(href):
                    raise VenueError("Unsafe venue resource name: %r" % href)
                if operation.get("delete"):
                    try:
                        collection.delete(href)
                    except (storage.ComponentNotFoundError, FileNotFoundError):
                        pass
                    continue
                text = str(operation["text"])
                components = read_components(text)
                if len(components) != 1:
                    raise VenueError("Generated venue event is not one component")
                item = Item(collection=collection, vobject_item=components[0])
                existing = next(
                    (found for name, found in collection.get_multi([href])
                     if name == href), None)
                if existing is not None and \
                        existing.serialize() == item.serialize():
                    continue
                collection.upload(href, item)

    def restore_deleted_item(self, item: types.CollectionOrItem) -> None:
        """Best-effort rollback used when a maintenance transaction fails."""
        if not isinstance(item, Item):
            return
        collection = item.collection
        if collection is None or item.href is None:
            return
        components = read_components(item.serialize())
        restored = Item(collection=collection, vobject_item=components[0])
        collection.upload(item.href, restored)

    # ------------------------------------------------------------------
    # Maintenance observation and conflict planning
    # ------------------------------------------------------------------

    def load_maintenance(self) -> List[Dict[str, Any]]:
        entries: List[Dict[str, Any]] = []
        for room_id, calendar_path in self.rooms.items():
            collection = self._collection(calendar_path)
            for item in collection.get_all():
                if self.item_is_protected(item):
                    continue
                start, end = maintenance_interval_from_item(item)
                entries.append({
                    "room_id": room_id,
                    "href": item.href or "",
                    "uid": str(getattr(item, "uid", "") or ""),
                    "start": start,
                    "end": end,
                    "hash": hashlib.sha256(
                        item.serialize().encode("utf-8")).hexdigest(),
                })
        return entries

    @staticmethod
    def maintenance_fingerprint(entries: Sequence[Mapping[str, Any]]) -> str:
        canonical = sorted(
            (str(entry["room_id"]), str(entry["href"]), str(entry["uid"]),
             format_utc(entry["start"]), format_utc(entry["end"]),
             str(entry.get("hash", "")))
            for entry in entries)
        return hashlib.sha256(
            json.dumps(canonical, sort_keys=True).encode("utf-8")).hexdigest()

    @staticmethod
    def _by_room(entries: Iterable[Mapping[str, Any]]
                 ) -> Dict[str, List[Tuple[datetime.datetime,
                                           datetime.datetime]]]:
        result: Dict[str, List[Tuple[datetime.datetime,
                                     datetime.datetime]]] = {}
        for entry in entries:
            result.setdefault(str(entry["room_id"]), []).append(
                (entry["start"], entry["end"]))
        return result

    @staticmethod
    def _slots_from_booking(booking: Mapping[str, Any]
                            ) -> List[Tuple[datetime.datetime,
                                            datetime.datetime]]:
        return [(parse_utc_timestamp(slot["start"]),
                 parse_utc_timestamp(slot["end"]))
                for slot in booking["slots"]]

    def _fits(self, slots: Sequence[Tuple[datetime.datetime,
                                          datetime.datetime]],
              room_id: str,
              occupancy: Mapping[str, List[Tuple[datetime.datetime,
                                                 datetime.datetime]]],
              maintenance_by_room: Mapping[str, List[Tuple[datetime.datetime,
                                                           datetime.datetime]]]
              ) -> bool:
        for start, end in slots:
            for m_start, m_end in maintenance_by_room.get(room_id, []):
                if intervals_overlap(start, end, m_start, m_end):
                    return False
            for o_start, o_end in occupancy.get(room_id, []):
                if intervals_overlap(start, end, o_start, o_end):
                    return False
        return True

    def solve_reconfiguration(
            self, state: Mapping[str, Any],
            maintenance: Sequence[Mapping[str, Any]],
            now: Optional[datetime.datetime] = None
    ) -> Dict[str, Any]:
        """Find the optimal complete room assignment.

        Returns ``{"assignments": ..., "moved_count": ...,
        "rank_vector": ...}``.  Raises :class:`VenueNoRoom` when no complete
        arrangement exists.
        """
        current_time = now or utcnow()
        maintenance_by_room = self._by_room(maintenance)
        bookings = [
            booking for booking in state["bookings"].values()
            if booking.get("status") == "active"
        ]
        bookings.sort(key=lambda b: (int(b.get("sequence", 0)),
                                     str(b.get("created_at", "")),
                                     str(b["id"])))

        occupancy: Dict[str, List[Tuple[datetime.datetime,
                                        datetime.datetime]]] = {
            room_id: [] for room_id in self.rooms}
        variables: List[Mapping[str, Any]] = []
        assignments: Dict[str, str] = {}

        for booking in bookings:
            slots = self._slots_from_booking(booking)
            first_start = min(start for start, _ in slots)
            unfinished = any(end > current_time for _, end in slots)
            current_room = str(booking["room_id"])
            if current_room not in self.rooms:
                raise VenueCalendarUnavailable(
                    "Booking %r points at unknown room %r" %
                    (booking["id"], current_room))
            if not unfinished:
                occupancy[current_room].extend(slots)
                assignments[str(booking["id"])] = current_room
            elif first_start <= current_time:
                # A started first session physically fixes the room.
                assignments[str(booking["id"])] = current_room
                occupancy[current_room].extend(slots)
            else:
                variables.append(booking)

        best_key: Optional[Tuple[int, Tuple[int, ...]]] = None
        best_assignments: Dict[str, str] = {}

        def search(index: int,
                   current_assignments: Dict[str, str],
                   current_occupancy: Dict[str, List[Tuple[datetime.datetime,
                                                           datetime.datetime]]],
                   moved_count: int,
                   rank_prefix: List[int]) -> None:
            nonlocal best_key, best_assignments
            if index == len(variables):
                key = (moved_count, tuple(rank_prefix))
                if best_key is None or key < best_key:
                    best_key = key
                    best_assignments = dict(current_assignments)
                return
            booking = variables[index]
            booking_id = str(booking["id"])
            current_room = str(booking["room_id"])
            slots = self._slots_from_booking(booking)
            preferences = [str(room) for room in booking["preferences"]]
            for rank, room_id in enumerate(preferences):
                if room_id not in self.rooms:
                    continue
                if not self._fits(slots, room_id, current_occupancy,
                                  maintenance_by_room):
                    continue
                new_moved = moved_count + (room_id != current_room)
                new_ranks = rank_prefix + [rank]
                lower_bound = (
                    new_moved,
                    tuple(new_ranks) + (0,) * (len(variables) - index - 1))
                if best_key is not None and lower_bound >= best_key:
                    continue
                added = list(slots)
                current_occupancy.setdefault(room_id, []).extend(added)
                current_assignments[booking_id] = room_id
                try:
                    search(index + 1, current_assignments,
                           current_occupancy, new_moved, new_ranks)
                finally:
                    current_occupancy[room_id] = [
                        interval for interval in current_occupancy[room_id]
                        if interval not in added]
                    current_assignments.pop(booking_id, None)

        search(0, assignments, occupancy, 0, [])
        if best_key is None:
            raise VenueNoRoom(
                "The changed maintenance schedule cannot be combined with "
                "all existing reservations in their accepted rooms")
        return {
            "assignments": best_assignments,
            "moved_count": int(best_key[0]),
            "rank_vector": best_key[1],
        }

    def _assert_prospective_feasible(
            self, prospective: Sequence[Mapping[str, Any]]) -> None:
        state = self._load_state()
        self.solve_reconfiguration(state, prospective)

    # ------------------------------------------------------------------
    # CalDAV maintenance mutation hooks
    # ------------------------------------------------------------------

    def _prospective_put(self, current: Sequence[Mapping[str, Any]],
                         room_id: str, href: str,
                         item: Item) -> List[Dict[str, Any]]:
        start, end = maintenance_interval_from_item(item)
        prospective = [
            dict(entry) for entry in current
            if not (str(entry["room_id"]) == room_id and
                    str(entry["href"]) == href)
        ]
        prospective.append({
            "room_id": room_id,
            "href": href,
            "uid": str(getattr(item, "uid", "") or ""),
            "start": start,
            "end": end,
            "hash": hashlib.sha256(
                item.serialize().encode("utf-8")).hexdigest(),
        })
        return prospective

    def preview_put(self, path: str, item: Item) -> Optional[Dict[str, str]]:
        room_id = self.room_for_path(path)
        if room_id is None:
            return None
        if self.path_is_booking_address(path) or self.item_is_protected(item):
            raise VenueProtected(
                "Reservation events are managed by the venue API")
        href = posixpath.basename(pathutils.strip_path(path))
        current = self.load_maintenance()
        prospective = self._prospective_put(current, room_id, href, item)
        self._assert_prospective_feasible(prospective)
        return {"kind": "PUT", "room_id": room_id, "href": href}

    def preview_delete(self, path: str, item: Item) -> Optional[Dict[str, str]]:
        room_id = self.room_for_path(path)
        if room_id is None or isinstance(item, storage.BaseCollection):
            return None
        if self.path_is_booking_address(path) or self.item_is_protected(item):
            raise VenueProtected(
                "Reservation events are managed by the venue API")
        href = posixpath.basename(pathutils.strip_path(path))
        current = self.load_maintenance()
        prospective = [
            dict(entry) for entry in current
            if not (str(entry["room_id"]) == room_id and
                    str(entry["href"]) == href)
        ]
        self._assert_prospective_feasible(prospective)
        return {"kind": "DELETE", "room_id": room_id, "href": href}

    def preview_move(self, path: str, to_path: str,
                     item: Item) -> Optional[Dict[str, str]]:
        source_room = self.room_for_path(path)
        destination_room = self.room_for_path(to_path)
        if source_room is None and destination_room is None:
            return None
        if self.path_is_booking_address(to_path) or \
                self.destination_is_protected(to_path) or \
                self.item_is_protected(item):
            raise VenueProtected(
                "Reservation events are managed by the venue API")
        if source_room is not None and destination_room is None:
            raise VenueProtected(
                "Maintenance entries must remain in a configured venue room")
        source_href = posixpath.basename(pathutils.strip_path(path))
        destination_href = posixpath.basename(pathutils.strip_path(to_path))
        current = self.load_maintenance()
        prospective = [dict(entry) for entry in current]
        if source_room is not None:
            prospective = [
                entry for entry in prospective
                if not (str(entry["room_id"]) == source_room and
                        str(entry["href"]) == source_href)
            ]
        if destination_room is not None:
            prospective = [
                entry for entry in prospective
                if not (str(entry["room_id"]) == destination_room and
                        str(entry["href"]) == destination_href)
            ]
            start, end = maintenance_interval_from_item(item)
            prospective.append({
                "room_id": destination_room,
                "href": destination_href,
                "uid": str(getattr(item, "uid", "") or ""),
                "start": start,
                "end": end,
                "hash": hashlib.sha256(
                    item.serialize().encode("utf-8")).hexdigest(),
            })
        self._assert_prospective_feasible(prospective)
        return {"kind": "MOVE", "source_room": source_room or "",
                "destination_room": destination_room or ""}

    def commit_maintenance_change(self) -> Dict[str, Any]:
        """Replan and commit booking assignments after a CalDAV change."""
        state = self._load_state()
        maintenance = self.load_maintenance()
        plan = self.solve_reconfiguration(state, maintenance)
        return self._apply_plan(state, maintenance, plan)

    def _apply_plan(self, state: Dict[str, Any],
                    maintenance: Sequence[Mapping[str, Any]],
                    plan: Mapping[str, Any]) -> Dict[str, Any]:
        operations: List[Dict[str, Any]] = []
        moved: List[Dict[str, str]] = []
        for booking_id, new_room in plan["assignments"].items():
            booking = state["bookings"].get(booking_id)
            if booking is None:
                continue
            old_room = str(booking["room_id"])
            if old_room == new_room:
                continue
            operations.extend(self._booking_move_ops(
                booking, old_room, str(new_room)))
            booking["room_id"] = str(new_room)
            booking["move_count"] = int(booking.get("move_count", 0)) + 1
            booking["moved_at"] = format_utc(utcnow())
            moved.append({"id": booking_id, "from": old_room,
                          "to": str(new_room)})
        state["revision"] = int(state.get("revision", 0)) + 1
        state["maintenance_fingerprint"] = self.maintenance_fingerprint(
            maintenance)
        self._commit(state, operations)
        return {
            "moved": moved,
            "moved_count": len(moved),
            "objective_moved_count": int(plan["moved_count"]),
            "rank_vector": list(plan["rank_vector"]),
        }

    def _reconcile_after_recovery(self) -> None:
        state = self._load_state()
        maintenance = self.load_maintenance()
        fingerprint = self.maintenance_fingerprint(maintenance)
        if state.get("maintenance_fingerprint") == fingerprint:
            return
        plan = self.solve_reconfiguration(state, maintenance)
        self._apply_plan(state, maintenance, plan)
        logger.info("Recovered venue arrangement after maintenance change")

    # ------------------------------------------------------------------
    # Booking API operations (caller holds the storage write lock)
    # ------------------------------------------------------------------

    def _get_booking(self, state: Mapping[str, Any],
                     booking_id: str) -> Dict[str, Any]:
        booking = state["bookings"].get(booking_id)
        if booking is None:
            raise VenueNotFound("Reservation %r does not exist" % booking_id)
        return booking  # type: ignore[no-any-return]

    def booking_view(self, booking: Mapping[str, Any]) -> Dict[str, Any]:
        room_id = str(booking["room_id"])
        if room_id not in self.rooms:
            raise VenueCalendarUnavailable(
                "Reservation %r is assigned to unknown room %r" %
                (booking.get("id"), room_id))
        slots = booking["slots"]
        first_start = parse_utc_timestamp(slots[0]["start"])
        current = utcnow()
        active = booking.get("status") == "active"
        return {
            "id": booking["id"],
            "request_id": booking.get("request_id", ""),
            "account": booking["account"],
            "topic": booking["topic"],
            "status": booking["status"],
            "room_id": room_id,
            "room": {
                "id": room_id,
                "calendar": self.rooms[room_id],
                "href": pathutils.unstrip_path(self.rooms[room_id], True),
            },
            "slots": [
                {
                    "start": str(slot["start"]),
                    "end": str(slot["end"]),
                    "href": slot_href(str(booking["id"]), index),
                }
                for index, slot in enumerate(slots)
            ],
            "preferences": list(booking["preferences"]),
            "accepted_at": booking.get("created_at", ""),
            "cancelled_at": booking.get("cancelled_at"),
            "move_count": int(booking.get("move_count", 0)),
            "moved_at": booking.get("moved_at"),
            "cancellable": bool(active and first_start > current),
        }

    def create_reservation(self, account: str, request_id: Any, topic: Any,
                           slots_value: Any,
                           rooms_value: Any) -> Tuple[Dict[str, Any], bool]:
        account = _normalize_account(account)
        if not isinstance(request_id, str) or not request_id.strip():
            raise VenueInvalidRequest("request_id must be a non-empty string")
        request_id = request_id.strip()
        if len(request_id) > 200:
            raise VenueInvalidRequest("request_id must be at most 200 chars")
        topic = _validate_topic(topic)
        slots = validate_slots(slots_value)
        preferences = validate_preferences(rooms_value, self.rooms)
        digest = content_hash(topic, slots, preferences)

        state = self._load_state()
        account_keys = state.setdefault("request_keys", {}).setdefault(
            account, {})
        previous = account_keys.get(request_id)
        if isinstance(previous, Mapping):
            if previous.get("content_hash") != digest:
                raise VenueRequestKeyConflict(
                    "request_id %r was already used with different content" %
                    request_id)
            previous_booking = self._get_booking(
                state, str(previous["booking_id"]))
            return self.booking_view(previous_booking), False

        maintenance = self.load_maintenance()
        maintenance_by_room = self._by_room(maintenance)
        occupancy: Dict[str, List[Tuple[datetime.datetime,
                                        datetime.datetime]]] = {
            room_id: [] for room_id in self.rooms}
        for existing_booking in state["bookings"].values():
            if existing_booking.get("status") == "active":
                occupancy.setdefault(str(existing_booking["room_id"]), []).extend(
                    self._slots_from_booking(existing_booking))

        chosen_room: Optional[str] = None
        for room_id in preferences:
            slot_intervals = self._slots_from_booking(
                {"slots": slots})
            if self._fits(slot_intervals, room_id, occupancy,
                          maintenance_by_room):
                chosen_room = room_id
                break
        if chosen_room is None:
            raise VenueNoRoom(
                "No preferred room can fit the complete slot group without "
                "maintenance or another reservation")

        booking_id = new_booking_id()
        now_text = format_utc(utcnow())
        booking: Dict[str, Any] = {
            "id": booking_id,
            "sequence": int(state.get("sequence", 0)) + 1,
            "account": account,
            "request_id": request_id,
            "topic": topic,
            "slots": slots,
            "preferences": preferences,
            "room_id": chosen_room,
            "status": "active",
            "created_at": now_text,
            "cancelled_at": None,
            "move_count": 0,
            "moved_at": None,
            "content_hash": digest,
        }
        state["sequence"] = int(state.get("sequence", 0)) + 1
        state["bookings"][booking_id] = booking
        account_keys[request_id] = {
            "booking_id": booking_id,
            "content_hash": digest,
        }
        state["maintenance_fingerprint"] = self.maintenance_fingerprint(
            maintenance)
        operations = self._booking_create_ops(booking, chosen_room)
        self._commit(state, operations)
        return self.booking_view(booking), True

    def list_for(self, account: str) -> List[Dict[str, Any]]:
        account = _normalize_account(account)
        state = self._load_state()
        bookings = [
            booking for booking in state["bookings"].values()
            if booking.get("account") == account
        ]
        bookings.sort(key=lambda b: (-int(b.get("sequence", 0)),
                                     str(b.get("created_at", "")),
                                     str(b["id"])))
        return [self.booking_view(booking) for booking in bookings]

    def view_for(self, account: str, booking_id: str) -> Dict[str, Any]:
        account = _normalize_account(account)
        if not BOOKING_ID_RE.fullmatch(booking_id or ""):
            raise VenueNotFound("Reservation %r does not exist" % booking_id)
        state = self._load_state()
        booking = self._get_booking(state, booking_id)
        if booking.get("account") != account:
            raise VenueNotOwner("Reservation %r does not exist" % booking_id)
        return self.booking_view(booking)

    def cancel(self, account: str, booking_id: str
               ) -> Tuple[Dict[str, Any], bool]:
        account = _normalize_account(account)
        if not BOOKING_ID_RE.fullmatch(booking_id or ""):
            raise VenueNotFound("Reservation %r does not exist" % booking_id)
        state = self._load_state()
        booking = self._get_booking(state, booking_id)
        if booking.get("account") != account:
            raise VenueNotOwner("Reservation %r does not exist" % booking_id)
        if booking.get("status") == "cancelled":
            return self.booking_view(booking), False
        first_start = parse_utc_timestamp(booking["slots"][0]["start"])
        if first_start <= utcnow():
            raise VenueCancelTooLate(
                "A reservation cannot be cancelled after its first slot has "
                "started")
        booking["status"] = "cancelled"
        booking["cancelled_at"] = format_utc(utcnow())
        operations = self._booking_delete_ops(booking, str(booking["room_id"]))
        self._commit(state, operations)
        return self.booking_view(booking), True
