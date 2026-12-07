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

"""Server-side reminder lists backed by ordinary local calendars.

Each configured account gets one reminder list, derived from one local
``multifilesystem`` ``VCALENDAR`` collection.  The reminder source is a
single ``DISPLAY`` ``VALARM`` with a trigger relative to ``DTSTART`` inside
an ordinary ``VEVENT``.  Supported events are single events with UTC times
and bounded daily/weekly recurrences (``COUNT`` up to 366), including
``EXDATE`` exclusions and single ``RECURRENCE-ID`` reschedules and
cancellations.  Everything else keeps working through CalDAV but never
produces reminders.

Every occurrence of an event has its own reminder lifecycle, identified by
the event ``UID`` and the original occurrence time (the ``RECURRENCE-ID``
value; for single events the ``DTSTART`` value).  A lifecycle carries a
processing state (pending, acknowledged, snoozed) that is shared by all
devices of the account.  Changing the actual start or the trigger time of
an occurrence restarts its lifecycle as a fresh, unacknowledged reminder;
deleting the event, excluding or cancelling the occurrence, or removing
the alarm ends the lifecycle.  Operation tokens handed out with the
reminder list are bound to one lifecycle and one processing-state
generation, so stale operations from other devices are rejected while a
repeated acknowledgement of the same operation stays safe.

The module owns:

* the projection from calendar content to reminder occurrences,
* the persisted per-account processing state,
* the reconciliation that keeps both consistent after PUT, MOVE, DELETE
  and whole-collection replacement or deletion, even across restarts.

Every public method must be called while the caller holds the storage
write lock.  The WSGI adapter in :mod:`radicale.app.reminders` and the
CalDAV write hooks do that.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import datetime
import json
import os
import tempfile
import threading
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Mapping, Optional, Set, Tuple

import vobject.base
from dateutil import rrule as dateutil_rrule
from zoneinfo import ZoneInfo

from radicale import config, pathutils, storage
from radicale.log import logger

REMINDER_STATE_VERSION = 1
# Maximum COUNT of a supported recurrence rule.
MAX_OCCURRENCES = 366

STATE_PENDING = "pending"
STATE_ACKNOWLEDGED = "acknowledged"
STATE_SNOOZED = "snoozed"

_DT_FORMAT = "%Y%m%dT%H%M%SZ"
_TOKEN_PREFIX = "rem1."

UTC = ZoneInfo("UTC")


class ReminderError(ValueError):
    """Base class for reminder request errors carrying an HTTP status."""

    status = 400
    tag = "reminder-invalid-request"

    def __init__(self, message: str) -> None:
        super().__init__(message)


class ReminderInvalidRequest(ReminderError):
    status = 400
    tag = "reminder-invalid-request"


class ReminderNotConfigured(ReminderError):
    status = 409
    tag = "reminder-not-configured"


class ReminderStale(ReminderError):
    """The token addresses a lifecycle that ended or was restarted."""
    status = 409
    tag = "reminder-stale"


class ReminderConflict(ReminderError):
    """The token does not match the current processing state."""
    status = 409
    tag = "reminder-conflict"


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(UTC)


def _format_utc(value: datetime.datetime) -> str:
    return value.astimezone(UTC).strftime(_DT_FORMAT)


def parse_utc_timestamp(value: Any) -> datetime.datetime:
    """Parse a strict single-instant ``YYYYMMDDTHHMMSSZ`` timestamp."""
    if not isinstance(value, str) or len(value) != len("20260101T000000Z"):
        raise ReminderInvalidRequest(
            "UTC timestamp must have the form YYYYMMDDTHHMMSSZ")
    if not value.endswith("Z") or "T" not in value:
        raise ReminderInvalidRequest(
            "UTC timestamp must have the form YYYYMMDDTHHMMSSZ")
    try:
        parsed = datetime.datetime.strptime(value, _DT_FORMAT)
    except ValueError as e:
        raise ReminderInvalidRequest(
            "Invalid UTC timestamp: %r" % value) from e
    return parsed.replace(tzinfo=UTC)


def _stored_timestamp(value: str) -> Optional[datetime.datetime]:
    """Parse a timestamp from persisted state; ``None`` when invalid."""
    try:
        return parse_utc_timestamp(value)
    except ReminderInvalidRequest:
        return None


def _utc_datetime(value: Any) -> Optional[datetime.datetime]:
    """Return an aware datetime at UTC offset zero, or ``None``.

    Only instants expressed in UTC are supported by the reminder feature.
    """
    if not isinstance(value, datetime.datetime) or value.tzinfo is None:
        return None
    if value.utcoffset() != datetime.timedelta(0):
        return None
    return value.astimezone(UTC)


def _content_line_value(component: vobject.base.Component, name: str) -> str:
    lines = component.contents.get(name.lower())
    if not lines:
        return ""
    return (lines[0].value or "").strip()


# ----------------------------------------------------------------------
# Projection: calendar content -> reminder occurrences


def _alarm_offset(event: vobject.base.Component
                  ) -> Tuple[bool, Optional[datetime.timedelta]]:
    """Inspect the ``VALARM`` of a ``VEVENT``.

    Returns ``(has_alarm, offset)``.  ``offset`` is ``None`` when the event
    carries alarms but not exactly one supported one (a single ``DISPLAY``
    alarm with a duration trigger relative to ``DTSTART``).
    """
    alarms = event.contents.get("valarm", [])
    if not alarms:
        return False, None
    if len(alarms) != 1:
        return True, None
    alarm = alarms[0]
    action = getattr(alarm, "action", None)
    if action is None or (action.value or "").strip().upper() != "DISPLAY":
        return True, None
    trigger = getattr(alarm, "trigger", None)
    if trigger is None:
        return True, None
    related = trigger.params.get("RELATED", ["START"])
    if related and related[0].strip().upper() != "START":
        return True, None
    if not isinstance(trigger.value, datetime.timedelta):
        return True, None
    return True, trigger.value


def _parse_rrule(value: Any) -> Optional[Tuple[Any, int, int]]:
    """Parse a supported ``RRULE`` into ``(freq, count, interval)``.

    Only bounded daily and weekly rules are supported: ``FREQ`` is
    ``DAILY`` or ``WEEKLY``, ``COUNT`` is present and at most
    ``MAX_OCCURRENCES``, and the only other allowed parts are ``INTERVAL``
    and ``WKST`` (the latter does not influence rules without ``BYDAY``).
    """
    if not isinstance(value, str):
        return None
    parts: Dict[str, str] = {}
    for chunk in value.strip().split(";"):
        name, separator, part_value = chunk.partition("=")
        if not separator:
            return None
        name = name.strip().upper()
        if name in parts:
            return None
        parts[name] = part_value.strip()
    freq_name = parts.get("FREQ", "").upper()
    if freq_name == "DAILY":
        freq = dateutil_rrule.DAILY
    elif freq_name == "WEEKLY":
        freq = dateutil_rrule.WEEKLY
    else:
        return None
    if set(parts) - {"FREQ", "COUNT", "INTERVAL", "WKST"}:
        return None
    try:
        count = int(parts["COUNT"])
    except (KeyError, ValueError):
        return None
    if not 1 <= count <= MAX_OCCURRENCES:
        return None
    try:
        interval = int(parts.get("INTERVAL", "1"))
    except ValueError:
        return None
    if interval < 1:
        return None
    return freq, count, interval


@dataclass
class Occurrence:
    """One reminder occurrence projected from calendar content."""

    uid: str
    rid: datetime.datetime
    start: datetime.datetime
    trigger_at: datetime.datetime
    summary: str

    @property
    def key(self) -> Tuple[str, str]:
        return self.uid, _format_utc(self.rid)


def _item_occurrences(vobject_item: vobject.base.Component
                      ) -> List[Occurrence]:
    """Compute the supported reminder occurrences of one calendar item.

    Unsupported shapes yield an empty list; the item itself stays usable
    through ordinary CalDAV.
    """
    if getattr(vobject_item, "name", "") != "VCALENDAR":
        return []
    events = [component for component in vobject_item.components()
              if component.name == "VEVENT"]
    masters = [event for event in events
               if not hasattr(event, "recurrence_id")]
    exceptions = [event for event in events
                  if hasattr(event, "recurrence_id")]
    if len(masters) != 1:
        return []
    master = masters[0]
    uid = _content_line_value(master, "UID")
    if not uid:
        return []
    if _content_line_value(master, "STATUS").upper() == "CANCELLED":
        return []
    dtstart = _utc_datetime(getattr(master, "dtstart", None) is not None
                            and master.dtstart.value)
    if dtstart is None:
        return []
    master_has_alarm, master_offset = _alarm_offset(master)
    if master_has_alarm and master_offset is None:
        # The master carries alarms, but not a single supported one.
        return []
    master_summary = _content_line_value(master, "SUMMARY")

    if master.contents.get("rdate"):
        return []
    rrules = master.contents.get("rrule", [])
    if len(rrules) > 1:
        return []
    if rrules:
        parsed = _parse_rrule(rrules[0].value)
        if parsed is None:
            return []
        freq, count, interval = parsed
        try:
            starts = list(dateutil_rrule.rrule(
                freq, dtstart=dtstart, count=count, interval=interval))
        except (ValueError, OverflowError):
            return []
    else:
        starts = [dtstart]

    excluded = set()
    for exdate in master.contents.get("exdate", []):
        values = exdate.value
        if not isinstance(values, list):
            values = [values]
        for value in values:
            moment = _utc_datetime(value)
            if moment is None:
                return []
            excluded.add(moment)

    # Original occurrence time -> actual start.
    base: Dict[datetime.datetime, datetime.datetime] = {}
    for start in starts:
        moment = start.astimezone(UTC)
        if moment not in excluded:
            base[moment] = moment

    offsets: Dict[datetime.datetime, Optional[datetime.timedelta]] = {}
    summaries: Dict[datetime.datetime, str] = {}
    for exception in exceptions:
        if exception.recurrence_id.params.get("RANGE"):
            # Range exceptions (for example THISANDFUTURE) are outside the
            # supported single-occurrence model.
            return []
        rid = _utc_datetime(exception.recurrence_id.value)
        if rid is None or rid not in base:
            continue
        status = _content_line_value(exception, "STATUS").upper()
        if status == "CANCELLED":
            del base[rid]
            continue
        new_start = _utc_datetime(
            getattr(exception, "dtstart", None) is not None
            and exception.dtstart.value)
        if new_start is None:
            # The occurrence is moved to a time outside the supported
            # model; it cannot produce a reliable reminder.
            del base[rid]
            continue
        base[rid] = new_start
        own_has_alarm, own_offset = _alarm_offset(exception)
        if own_has_alarm:
            # An exception with its own alarm uses it when supported;
            # an unsupported own alarm silences this occurrence.
            offsets[rid] = own_offset
        summary = _content_line_value(exception, "SUMMARY")
        if summary:
            summaries[rid] = summary

    occurrences = []
    for rid, start in base.items():
        offset = offsets.get(rid, master_offset)
        if offset is None:
            continue
        occurrences.append(Occurrence(
            uid=uid, rid=rid, start=start, trigger_at=start + offset,
            summary=summaries.get(rid, master_summary)))
    return occurrences


# ----------------------------------------------------------------------
# Persisted processing state


def _new_instance() -> str:
    return binascii.hexlify(os.urandom(16)).decode("ascii")


@dataclass
class ReminderRecord:
    """The processing state of one reminder lifecycle."""

    uid: str
    rid: str
    instance: str
    start: str
    trigger_at: str
    summary: str
    state: str = STATE_PENDING
    generation: int = 0
    snooze_until: Optional[str] = None
    ack_from_generation: Optional[int] = None

    @property
    def key(self) -> Tuple[str, str]:
        return self.uid, self.rid

    def to_dict(self) -> Dict[str, Any]:
        return {
            "uid": self.uid,
            "rid": self.rid,
            "instance": self.instance,
            "start": self.start,
            "trigger_at": self.trigger_at,
            "summary": self.summary,
            "state": self.state,
            "generation": self.generation,
            "snooze_until": self.snooze_until,
            "ack_from_generation": self.ack_from_generation,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ReminderRecord":
        uid = payload["uid"]
        rid = payload["rid"]
        instance = payload["instance"]
        start = payload["start"]
        trigger_at = payload["trigger_at"]
        if not all(isinstance(value, str) and value
                   for value in (uid, rid, instance, start, trigger_at)):
            raise ValueError("Invalid persisted reminder record")
        if _stored_timestamp(rid) is None or \
                _stored_timestamp(start) is None or \
                _stored_timestamp(trigger_at) is None:
            raise ValueError("Invalid persisted reminder timestamp")
        state = str(payload.get("state", STATE_PENDING))
        if state not in (STATE_PENDING, STATE_ACKNOWLEDGED, STATE_SNOOZED):
            raise ValueError("Invalid persisted reminder state: %r" % state)
        generation = payload.get("generation", 0)
        if isinstance(generation, bool) or not isinstance(generation, int) \
                or generation < 0:
            raise ValueError("Invalid persisted reminder generation")
        snooze_until = payload.get("snooze_until")
        if snooze_until is not None:
            if not isinstance(snooze_until, str) or \
                    _stored_timestamp(snooze_until) is None:
                raise ValueError("Invalid persisted snooze timestamp")
        ack_from_generation = payload.get("ack_from_generation")
        if ack_from_generation is not None and (
                isinstance(ack_from_generation, bool) or
                not isinstance(ack_from_generation, int)):
            raise ValueError("Invalid persisted acknowledgement marker")
        summary = payload.get("summary", "")
        return cls(
            uid=uid, rid=rid, instance=instance, start=start,
            trigger_at=trigger_at, summary=str(summary), state=state,
            generation=generation, snooze_until=snooze_until,
            ack_from_generation=ack_from_generation)


def _encode_token(record: ReminderRecord) -> str:
    payload = json.dumps({
        "u": record.uid,
        "r": record.rid,
        "i": record.instance,
        "g": record.generation,
    }, separators=(",", ":")).encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return _TOKEN_PREFIX + encoded


def _decode_token(token: Any) -> Tuple[str, str, str, int]:
    if not isinstance(token, str) or not token.startswith(_TOKEN_PREFIX):
        raise ReminderInvalidRequest("Malformed reminder token")
    encoded = token[len(_TOKEN_PREFIX):]
    try:
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, binascii.Error, UnicodeDecodeError) as e:
        raise ReminderInvalidRequest("Malformed reminder token") from e
    if not isinstance(payload, dict):
        raise ReminderInvalidRequest("Malformed reminder token")
    uid = payload.get("u")
    rid = payload.get("r")
    instance = payload.get("i")
    generation = payload.get("g")
    if not isinstance(uid, str) or not uid or \
            not isinstance(rid, str) or not rid or \
            not isinstance(instance, str) or not instance:
        raise ReminderInvalidRequest("Malformed reminder token")
    if isinstance(generation, bool) or not isinstance(generation, int) \
            or generation < 0:
        raise ReminderInvalidRequest("Malformed reminder token")
    return uid, rid, instance, generation


def _effective_state(record: ReminderRecord, now: datetime.datetime) -> str:
    """The state of a record at ``now`` (expired snoozes are pending)."""
    if record.state == STATE_SNOOZED:
        until = (_stored_timestamp(record.snooze_until)
                 if record.snooze_until else None)
        if until is not None and until > now:
            return STATE_SNOOZED
        return STATE_PENDING
    return record.state


class ReminderManager:
    """Owns reminder projections and the persisted processing state."""

    def __init__(self, configuration: config.Configuration,
                 storage_: storage.BaseStorage) -> None:
        self.configuration = configuration
        self.storage = storage_
        raw_calendars = configuration.get("reminders", "calendars") or {}
        collisions = self._calendar_collisions(raw_calendars)
        self.calendars: Dict[str, str] = {}
        for account, calendar in raw_calendars.items():
            account = str(account)
            calendar = str(calendar)
            if calendar in collisions:
                continue
            if not pathutils.is_safe_filesystem_path_component(account):
                logger.warning("Reminder calendar for unsafe account name "
                               "%r is ignored", account)
                continue
            self.calendars[account] = calendar
        state_folder = configuration.get("reminders", "state_folder")
        if not state_folder:
            state_folder = os.path.join(
                getattr(storage_, "_filesystem_folder",
                        configuration.get("storage", "filesystem_folder")),
                ".Radicale.reminders")
        self.state_folder = state_folder
        self._accounts_folder = os.path.join(state_folder, "accounts")
        self._write_lock = threading.RLock()
        if self.calendars:
            logger.info("Reminder calendars configured for %d accounts: %s",
                        len(self.calendars),
                        ", ".join(sorted(self.calendars)))
            # Bring the persisted processing state in line with the
            # calendar content before serving requests.  This also covers
            # interruptions between a calendar write and its reconcile.
            with self.storage.acquire_lock("w", "", request="REMINDERS"):
                for account in sorted(self.calendars):
                    try:
                        self._reconcile(account)
                    except Exception:
                        logger.warning("Failed to reconcile reminders for "
                                       "account %r", account, exc_info=True)

    @staticmethod
    def _calendar_collisions(raw_calendars: Mapping[str, str]
                             ) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for calendar in raw_calendars.values():
            calendar = str(calendar)
            counts[calendar] = counts.get(calendar, 0) + 1
        collisions = {calendar: count
                      for calendar, count in counts.items() if count > 1}
        for calendar in sorted(collisions):
            logger.warning(
                "Reminder calendar %r is configured for several accounts; "
                "accounts sharing one calendar cannot keep separate "
                "reminder lists and are disabled", calendar)
        return collisions

    # ------------------------------------------------------------------
    # Configuration and path helpers

    def match(self, path: str) -> bool:
        return path == "/.reminders" or path.startswith("/.reminders/")

    def account_calendar(self, account: str) -> Optional[str]:
        return self.calendars.get(account)

    def require_account(self, account: str) -> None:
        if account not in self.calendars:
            raise ReminderNotConfigured(
                "No reminder calendar is configured for account %r" %
                account)

    def accounts_for_path(self, path: str) -> Iterator[str]:
        """Yield the accounts whose reminder calendar contains ``path``.

        The path affects an account when it is the calendar itself, an
        item inside it, or an ancestor collection (replacing or deleting
        an ancestor removes the calendar too).
        """
        key = pathutils.strip_path(path)
        for account, calendar in self.calendars.items():
            if not key or key == calendar or \
                    key.startswith(calendar + "/") or \
                    calendar.startswith(key + "/"):
                yield account

    def sync_after_change(self, *paths: str) -> None:
        """Reconcile the reminder state of accounts affected by a write.

        Must be called with the storage write lock held, after the calendar
        change was applied.  Failures are logged and left to the next
        reconcile (every reminder request reconciles first).
        """
        if not self.calendars:
            return
        accounts: Set[str] = set()
        for path in paths:
            accounts.update(self.accounts_for_path(path))
        for account in sorted(accounts):
            try:
                self._reconcile(account)
            except Exception:
                logger.error("Failed to reconcile reminders for account %r "
                             "after a calendar change", account,
                             exc_info=True)

    # ------------------------------------------------------------------
    # Persistence helpers

    def _atomic_write_json(self, path: str, payload: Mapping[str, Any]
                           ) -> None:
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

    def _state_path(self, account: str) -> str:
        return os.path.join(self._accounts_folder, account + ".json")

    def _load_state(self, account: str
                    ) -> Dict[Tuple[str, str], ReminderRecord]:
        path = self._state_path(account)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError):
            logger.warning("Reminder state for account %r cannot be read; "
                           "starting with an empty state", account,
                           exc_info=True)
            return {}
        if not isinstance(payload, dict) or \
                payload.get("version") != REMINDER_STATE_VERSION:
            logger.warning("Reminder state for account %r has an "
                           "unsupported layout; starting with an empty "
                           "state", account)
            return {}
        raw_records = payload.get("records")
        if not isinstance(raw_records, list):
            logger.warning("Reminder state for account %r is invalid; "
                           "starting with an empty state", account)
            return {}
        records: Dict[Tuple[str, str], ReminderRecord] = {}
        for entry in raw_records:
            if not isinstance(entry, dict):
                continue
            try:
                record = ReminderRecord.from_dict(entry)
            except ValueError:
                logger.warning("Skipping invalid reminder record for "
                               "account %r", account, exc_info=True)
                continue
            records[record.key] = record
        return records

    def _write_state(self, account: str,
                     records: Dict[Tuple[str, str], ReminderRecord]) -> None:
        payload = {
            "version": REMINDER_STATE_VERSION,
            "records": [record.to_dict() for record in sorted(
                records.values(), key=lambda record: record.key)],
        }
        self._atomic_write_json(self._state_path(account), payload)

    # ------------------------------------------------------------------
    # Projection and reconciliation

    def _collection(self, calendar: str) -> Optional[storage.BaseCollection]:
        path = pathutils.unstrip_path(calendar, True)
        try:
            collection = next(iter(self.storage.discover(path)), None)
        except Exception:
            logger.warning("Reminder calendar %r cannot be opened",
                           calendar, exc_info=True)
            return None
        if not isinstance(collection, storage.BaseCollection):
            return None
        if collection.tag != "VCALENDAR":
            return None
        return collection

    def _compute_projection(self, account: str
                            ) -> Dict[Tuple[str, str], Occurrence]:
        projection: Dict[Tuple[str, str], Occurrence] = {}
        calendar = self.calendars.get(account)
        if calendar is None:
            return projection
        collection = self._collection(calendar)
        if collection is None:
            return projection
        for item in collection.get_all():
            try:
                occurrences = _item_occurrences(item.vobject_item)
            except Exception:
                logger.warning("Failed to compute reminder occurrences of "
                               "item %r in %r", item.href, calendar,
                               exc_info=True)
                continue
            for occurrence in occurrences:
                projection[occurrence.key] = occurrence
        return projection

    def _reconcile(self, account: str
                   ) -> Dict[Tuple[str, str], ReminderRecord]:
        """Align the persisted processing state with the calendar content.

        Unchanged occurrences keep their processing state.  Occurrences
        whose actual start or trigger time changed restart as fresh,
        unacknowledged lifecycles with a new instance.  Vanished
        occurrences end their lifecycle.  Must be called with the storage
        write lock held.
        """
        projection = self._compute_projection(account)
        records = self._load_state(account)
        changed = False
        new_records: Dict[Tuple[str, str], ReminderRecord] = {}
        for key, occurrence in projection.items():
            start = _format_utc(occurrence.start)
            trigger_at = _format_utc(occurrence.trigger_at)
            existing = records.get(key)
            if existing is not None and existing.start == start and \
                    existing.trigger_at == trigger_at:
                # Unchanged lifecycle: keep the processing state and only
                # follow display attributes such as the summary.
                if existing.summary != occurrence.summary:
                    existing.summary = occurrence.summary
                    changed = True
                new_records[key] = existing
            else:
                # New occurrence, or the actual start or trigger time
                # changed: a fresh, unacknowledged lifecycle begins and old
                # tokens stop matching it.
                new_records[key] = ReminderRecord(
                    uid=occurrence.uid, rid=key[1],
                    instance=_new_instance(), start=start,
                    trigger_at=trigger_at, summary=occurrence.summary)
                changed = True
        if new_records.keys() != records.keys():
            changed = True
        if changed:
            self._write_state(account, new_records)
        return new_records

    # ------------------------------------------------------------------
    # Views

    @staticmethod
    def _record_view(record: ReminderRecord, now: datetime.datetime,
                     with_state: bool = False) -> Dict[str, Any]:
        view: Dict[str, Any] = {
            "token": _encode_token(record),
            "uid": record.uid,
            "recurrence_id": record.rid,
            "summary": record.summary,
            "start": record.start,
            "trigger_at": record.trigger_at,
        }
        if with_state:
            view["state"] = _effective_state(record, now)
            if record.snooze_until is not None:
                view["snooze_until"] = record.snooze_until
        return view

    def _find_record(self, records: Dict[Tuple[str, str], ReminderRecord],
                     token: Any) -> Tuple[ReminderRecord, int]:
        uid, rid, instance, generation = _decode_token(token)
        record = records.get((uid, rid))
        if record is None or record.instance != instance:
            raise ReminderStale(
                "The reminder addressed by the token no longer exists; "
                "its lifecycle ended or was restarted")
        return record, generation

    # ------------------------------------------------------------------
    # Endpoint operations (caller holds the storage write lock)

    def list_due(self, account: str, now: datetime.datetime
                 ) -> Dict[str, Any]:
        """List due, unacknowledged reminders of ``account``."""
        self.require_account(account)
        records = self._reconcile(account)
        due = []
        for record in records.values():
            if _effective_state(record, now) != STATE_PENDING:
                continue
            trigger_at = _stored_timestamp(record.trigger_at)
            if trigger_at is None or trigger_at > now:
                continue
            due.append(record)
        due.sort(key=lambda record: (record.trigger_at, record.uid,
                                     record.rid))
        return {
            "server_time": _format_utc(now),
            "reminders": [self._record_view(record, now) for record in due],
        }

    def acknowledge(self, account: str, token: Any,
                    now: datetime.datetime) -> Tuple[Dict[str, Any], bool]:
        """Acknowledge one reminder occurrence.

        Returns the updated view and whether the state changed.  Repeating
        the acknowledgement that already succeeded is a safe no-op.
        """
        self.require_account(account)
        records = self._reconcile(account)
        record, generation = self._find_record(records, token)
        if generation == record.generation:
            record.state = STATE_ACKNOWLEDGED
            record.snooze_until = None
            record.ack_from_generation = generation
            record.generation += 1
            self._write_state(account, records)
            return self._record_view(record, now, with_state=True), True
        if record.state == STATE_ACKNOWLEDGED and \
                record.ack_from_generation == generation:
            # The same acknowledgement was already committed.
            return self._record_view(record, now, with_state=True), False
        raise ReminderConflict(
            "The reminder state changed in the meantime; refresh the "
            "reminder list")

    def snooze(self, account: str, token: Any, until_value: Any,
               now: datetime.datetime) -> Dict[str, Any]:
        """Snooze one reminder occurrence until a future UTC instant."""
        self.require_account(account)
        until = parse_utc_timestamp(until_value)
        if until <= now:
            raise ReminderInvalidRequest(
                "until must be a future UTC timestamp")
        records = self._reconcile(account)
        record, generation = self._find_record(records, token)
        if generation != record.generation:
            raise ReminderConflict(
                "The reminder state changed in the meantime; refresh the "
                "reminder list")
        if record.state == STATE_ACKNOWLEDGED:
            raise ReminderConflict(
                "The reminder is already acknowledged")
        record.state = STATE_SNOOZED
        record.snooze_until = _format_utc(until)
        record.generation += 1
        self._write_state(account, records)
        return self._record_view(record, now, with_state=True)
