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

"""Read-only federated calendars built on top of the local storage.

A federated calendar has its own URL path and an ordered list of local
Radicale collection paths.  For every logged-in user, the manager merges
only readable ``VEVENT`` resources.  UIDs are deduplicated by priority.

The virtual collection objects in this module are intentionally read-only
views.  All protocol handling is in
:mod:`radicale.app.federation`.
"""

from __future__ import annotations

import contextlib
import json
import os
import posixpath
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from hashlib import sha256
from typing import (Dict, Iterable, Iterator, List, Mapping, Optional, Tuple,
                    Union)

from radicale import config, pathutils, rights, storage
from radicale.item import Item, get_etag
from radicale.log import logger

SYNC_TOKEN_PREFIX = "http://radicale.org/ns/federation-sync/"
TOKEN_NAME_RE = re.compile(r"^[0-9a-f]{64}$")
TOKEN_RECORD_VERSION = 1


@dataclass(frozen=True)
class FederationCalendar:
    """Static configuration of one federated calendar."""

    id: str
    path: str
    key: str
    displayname: str
    sources: Tuple[str, ...]


@dataclass
class FederationEntry:
    """One winning VEVENT resource in a complete federated view."""

    uid: str
    href: str
    text: str
    etag: str
    component_name: str
    time_range: Tuple[int, int]
    last_modified: str
    source_key: str
    source_href: str


@dataclass
class FederationView:
    """A complete, user-specific snapshot of a federated calendar."""

    calendar: FederationCalendar
    user: str
    entries: Dict[str, FederationEntry] = field(default_factory=dict)

    def state(self) -> Dict[str, str]:
        """Return stable ``federated href -> resource ETag`` state."""
        return {href: entry.etag for href, entry in self.entries.items()}

    @property
    def ctag(self) -> str:
        """Collection change identifier for this exact effective view."""
        canonical = "".join(
            "%s\x00%s\n" % (href, self.entries[href].etag)
            for href in sorted(self.entries))
        return get_etag(canonical)

    @property
    def last_modified(self) -> str:
        """Latest source modification time represented by the view."""
        best_dt = None
        for entry in self.entries.values():
            try:
                entry_dt = parsedate_to_datetime(entry.last_modified)
            except (TypeError, ValueError):
                entry_dt = None
            if entry_dt is not None and (best_dt is None or entry_dt > best_dt):
                best_dt = entry_dt
        if best_dt is not None:
            return best_dt.strftime("%a, %d %b %Y %H:%M:%S GMT")
        return time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime())


def federated_href_for_uid(uid: str) -> str:
    """Return the stable federated resource address for a UID.

    The address is derived only from the UID and the federated calendar
    (the caller supplies the calendar collection path).  It therefore does
    not change when the winning source file is renamed, when another source
    takes over, or when the UID temporarily disappears and reappears.
    """
    digest = sha256(uid.encode("utf-8")).hexdigest()
    return "%s.ics" % digest


class FederationTokenStore:
    """Persistent, user- and calendar-scoped sync cursor records."""

    def __init__(self, folder: str, token_age: int) -> None:
        self.folder = folder
        self.token_age = token_age
        self._write_lock = threading.RLock()
        os.makedirs(self.folder, exist_ok=True)

    @staticmethod
    def token_name_for_state(calendar: FederationCalendar, user: str,
                             state: Mapping[str, str]) -> str:
        digest = sha256()
        digest.update(b"radicale-federation-sync-token-v1\x00")
        digest.update(user.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(calendar.id.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(calendar.path.encode("utf-8"))
        digest.update(b"\x00")
        for href in sorted(state):
            digest.update(href.encode("utf-8"))
            digest.update(b"\x00")
            digest.update(state[href].encode("utf-8"))
            digest.update(b"\n")
        return digest.hexdigest()

    @staticmethod
    def token_uri(name: str) -> str:
        return SYNC_TOKEN_PREFIX + name

    @staticmethod
    def parse_token(old_token: str) -> str:
        if not old_token or not old_token.startswith(SYNC_TOKEN_PREFIX):
            raise ValueError("Malformed federation sync token: %r" %
                             (old_token or ""))
        name = old_token[len(SYNC_TOKEN_PREFIX):]
        if not TOKEN_NAME_RE.fullmatch(name):
            raise ValueError("Malformed federation sync token name: %r" %
                             old_token)
        return name

    def _record_path(self, name: str) -> str:
        if not TOKEN_NAME_RE.fullmatch(name):
            raise ValueError("Invalid federation sync token name")
        return os.path.join(self.folder, name + ".json")

    def _sync_directory(self, path: str) -> None:
        try:
            fd = os.open(path, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def _atomic_write_json(self, path: str, payload: Mapping[str, object]
                           ) -> None:
        with self._write_lock:
            parent = os.path.dirname(path)
            fd, temporary_name = tempfile.mkstemp(
                prefix=".Radicale-federation-token-", suffix=".tmp",
                dir=parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, sort_keys=True,
                              separators=(",", ":"))
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(temporary_name, 0o600)
                os.replace(temporary_name, path)
                self._sync_directory(parent)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(temporary_name)
                raise

    def issue_current(self, calendar: FederationCalendar, user: str,
                      state: Mapping[str, str]) -> str:
        """Persist the current view state and return its sync credential."""
        name = self.token_name_for_state(calendar, user, state)
        path = self._record_path(name)
        now = time.time()
        created_at = now
        try:
            with open(path, "r", encoding="utf-8") as handle:
                old_record = json.load(handle)
            if isinstance(old_record, dict):
                created_at = float(old_record.get("created_at", now))
        except (FileNotFoundError, json.JSONDecodeError, OSError,
                ValueError, TypeError):
            created_at = now
        payload = {
            "version": TOKEN_RECORD_VERSION,
            "user": user,
            "calendar_id": calendar.id,
            "calendar_path": calendar.path,
            "created_at": created_at,
            "expires_at": now + self.token_age,
            "state": dict(state),
        }
        self._atomic_write_json(path, payload)
        return self.token_uri(name)

    def load_valid(self, old_token: str, calendar: FederationCalendar,
                   user: str) -> Mapping[str, object]:
        """Load and validate an old sync credential.

        Raises ``ValueError`` for malformed, unknown, expired, cross-user
        or cross-calendar credentials.  The CalDAV layer maps that to
        ``D:valid-sync-token``.
        """
        name = self.parse_token(old_token)
        path = self._record_path(name)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                record = json.load(handle)
        except FileNotFoundError as e:
            raise ValueError("Federation sync token is unknown") from e
        except (json.JSONDecodeError, OSError) as e:
            raise ValueError("Federation sync token cannot be read") from e
        if not isinstance(record, dict) or record.get("version") != \
                TOKEN_RECORD_VERSION:
            raise ValueError("Federation sync token record is invalid")
        if record.get("user") != user:
            raise ValueError("Federation sync token belongs to another user")
        if record.get("calendar_id") != calendar.id or \
                record.get("calendar_path") != calendar.path:
            raise ValueError(
                "Federation sync token belongs to another federated calendar")
        try:
            expires_at = float(record.get("expires_at", 0))
        except (TypeError, ValueError) as e:
            raise ValueError("Federation sync token expiry is invalid") from e
        if time.time() >= expires_at:
            with contextlib.suppress(OSError):
                os.unlink(path)
            raise ValueError("Federation sync token has expired")
        state = record.get("state", {})
        if not isinstance(state, dict):
            raise ValueError("Federation sync token state is invalid")
        return record


class FederationManager:
    """Match request paths and build user-specific federated views."""

    def __init__(self, configuration: "config.Configuration",
                 storage_: storage.BaseStorage,
                 rights_: rights.BaseRights) -> None:
        self.configuration = configuration
        self.storage = storage_
        self.rights = rights_
        raw_calendars = configuration.get("federation", "calendars")
        self.calendars: Tuple[FederationCalendar, ...] = tuple(
            FederationCalendar(
                id=str(item["id"]),
                path=str(item["path"]),
                key=str(item["key"]),
                displayname=str(item["displayname"]),
                sources=tuple(item["sources"]),
            ) for item in raw_calendars)
        self._by_key = {calendar.key: calendar for calendar in self.calendars}
        state_folder = configuration.get("federation", "state_folder")
        if not state_folder:
            state_folder = os.path.join(
                getattr(storage_, "_filesystem_folder",
                        configuration.get("storage", "filesystem_folder")),
                ".Radicale.federation")
        self.state_folder = state_folder
        self.tokens = FederationTokenStore(
            os.path.join(state_folder, "sync-tokens"),
            int(configuration.get("federation", "sync_token_age")))
        logger.info("Federation calendars configured: %d",
                    len(self.calendars))
        for calendar in self.calendars:
            logger.info("Federation calendar %r at %r sources=%r",
                        calendar.id, calendar.path, calendar.sources)

    def match(self, path: str) -> Optional[FederationCalendar]:
        """Return the calendar configured for a request path.

        The match covers the collection address and all of its item
        descendants.  If configured addresses overlap, the longest match
        wins.
        """
        if not path:
            return None
        key = path.strip("/")
        best: Optional[FederationCalendar] = None
        for calendar in self.calendars:
            if key == calendar.key or key.startswith(calendar.key + "/"):
                if best is None or len(calendar.key) > len(best.key):
                    best = calendar
        return best

    def build_view(self, calendar: FederationCalendar,
                   user: str) -> FederationView:
        """Build one complete readable winning-resource snapshot.

        The caller must hold the storage read lock for the whole call so
        that a concurrent cross-calendar MOVE cannot be observed as a mix
        of before- and after-move states.
        """
        view = FederationView(calendar=calendar, user=user)
        for priority, source_key in enumerate(calendar.sources):
            source_url = pathutils.unstrip_path(source_key, True)
            try:
                permissions = self.rights.authorization(user, source_url)
            except Exception:
                logger.exception(
                    "Rights backend failed for federation source %r and user "
                    "%r; treating source as unreadable", source_url, user)
                permissions = ""
            if not rights.intersect(permissions, "r"):
                logger.debug(
                    "Federation source %r skipped for user %r: rights=%r",
                    source_url, user, permissions)
                continue

            try:
                source = next(iter(self.storage.discover(
                    source_url, depth="0")), None)
            except Exception:
                logger.exception(
                    "Failed to discover federation source %r", source_url)
                continue
            if not isinstance(source, storage.BaseCollection):
                logger.debug("Federation source %r is not a collection",
                             source_url)
                continue
            if source.tag != "VCALENDAR":
                logger.debug(
                    "Federation source %r has tag %r; only VCALENDAR sources "
                    "are merged", source_url, source.tag)
                continue

            try:
                source_items = list(source.get_all())
            except Exception:
                logger.exception(
                    "Failed to enumerate federation source %r", source_url)
                continue

            for source_item in source_items:
                try:
                    if source_item.component_name != "VEVENT":
                        continue
                    uid = source_item.uid
                    if not uid:
                        logger.debug(
                            "Skipping VEVENT without UID in %r", source_url)
                        continue
                    href = federated_href_for_uid(uid)
                    if href in view.entries:
                        # A higher-priority source already won this UID.
                        continue
                    text = source_item.serialize()
                    entry = FederationEntry(
                        uid=uid,
                        href=href,
                        text=text,
                        etag=source_item.etag,
                        component_name=source_item.component_name,
                        time_range=tuple(source_item.time_range),
                        last_modified=source_item.last_modified or "",
                        source_key=source_key,
                        source_href=source_item.href or "",
                    )
                    view.entries[href] = entry
                    logger.debug(
                        "Federation winner uid=%r href=%r priority=%d "
                        "source=%s/%s", uid, href, priority, source_key,
                        entry.source_href)
                except Exception:
                    logger.warning(
                        "Skipping broken federation candidate in source %r",
                        source_url, exc_info=True)
        return view


class FederatedCollection(storage.BaseCollection):
    """A read-only virtual CalDAV collection backed by one view."""

    def __init__(self, manager: FederationManager,
                 calendar: FederationCalendar, user: str,
                 view: FederationView) -> None:
        super().__init__()
        self._manager = manager
        self.calendar = calendar
        self._user = user
        self._view = view

    @property
    def path(self) -> str:
        return self.calendar.key

    @property
    def owner(self) -> str:
        # The virtual address is independent of a Radicale principal.
        return ""

    @property
    def tag(self) -> str:
        return "VCALENDAR"

    @property
    def etag(self) -> str:
        return self._view.ctag

    @property
    def last_modified(self) -> str:
        return self._view.last_modified

    def get_meta(self, key: Optional[str] = None
                 ) -> Union[Mapping[str, str], Optional[str]]:
        meta: Mapping[str, str] = {
            "tag": "VCALENDAR",
            "D:displayname": self.calendar.displayname,
            "C:supported-calendar-component-set": "VEVENT",
            "D:description": "Read-only federated calendar",
        }
        if key is None:
            return dict(meta)
        return meta.get(key)

    def _make_item(self, entry: FederationEntry) -> Item:
        return Item(
            collection_path=self.path,
            collection=self,
            href=entry.href,
            last_modified=entry.last_modified,
            text=entry.text,
            etag=entry.etag,
            uid=entry.uid,
            name="VCALENDAR",
            component_name=entry.component_name,
            time_range=entry.time_range,
        )

    def get_all(self) -> Iterator[Item]:
        for href in sorted(self._view.entries):
            yield self._make_item(self._view.entries[href])

    def get_multi(self, hrefs: Iterable[str]
                  ) -> Iterator[Tuple[str, Optional[Item]]]:
        seen = set()
        for requested_href in hrefs:
            name = requested_href
            if "/" in name:
                name = posixpath.basename(name.strip("/"))
            if name in seen:
                continue
            seen.add(name)
            entry = self._view.entries.get(name)
            yield name, self._make_item(entry) if entry is not None else None

    def sync(self, old_token: str = ""
             ) -> Tuple[str, Iterable[str]]:
        current_state = self._view.state()
        if not old_token:
            current_token = self._manager.tokens.issue_current(
                self.calendar, self._user, current_state)
            return current_token, list(self._view.entries.keys())

        # Validate the supplied cursor before persisting a new current
        # credential.  In particular, an expired or cross-scope token must
        # not be refreshed as a side effect of this request.
        record = self._manager.tokens.load_valid(
            old_token, self.calendar, self._user)
        current_token = self._manager.tokens.issue_current(
            self.calendar, self._user, current_state)
        old_state = record.get("state", {})
        assert isinstance(old_state, dict)
        changes: List[str] = []
        for href, etag in current_state.items():
            if old_state.get(href) != etag:
                changes.append(href)
        for href in old_state:
            if href not in current_state:
                changes.append(href)
        return current_token, changes
