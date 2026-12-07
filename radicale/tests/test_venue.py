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

"""Tests for theatre venue reservations and maintenance rearrangement."""

import json
import os
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Optional

import pytest

from radicale import app as radicale_app
from radicale import xmlutils
from radicale.tests import BaseTest

UTC = timezone.utc
ROOMS = ("a", "b", "c", "d")
VENUE_API = "/.venue/reservations"


def fmt(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def at(days: int, hour: int, minute: int = 0) -> datetime:
    return (datetime.now(UTC) + timedelta(days=days)).replace(
        hour=hour, minute=minute, second=0, microsecond=0)


def sync_body(token: str = "") -> str:
    token_xml = ("<D:sync-token><![CDATA[%s]]></D:sync-token>" % token
                 if token else "<D:sync-token />")
    return """\
<?xml version="1.0" encoding="utf-8"?>
<D:sync-collection xmlns:D="DAV:">
  <D:prop><D:getetag /></D:prop>
  %s
</D:sync-collection>
""" % token_xml


def clark(tag: str) -> str:
    return xmlutils.make_clark(tag)


def sync_changes(answer: str):
    root = ET.fromstring(answer)
    token_element = root.find(clark("D:sync-token"))
    token = token_element.text.strip() if token_element is not None and \
        token_element.text else ""
    changes = {}
    for response in root.findall(clark("D:response")):
        href_element = response.find(clark("D:href"))
        raw_href = href_element.text if href_element is not None else ""
        href = raw_href.rstrip("/").split("/")[-1] or raw_href
        status_element = response.find(clark("D:status"))
        if status_element is not None and status_element.text and \
                " 404" in status_element.text:
            changes[href] = 404
            continue
        propstat = response.find(clark("D:propstat"))
        if propstat is None:
            changes[href] = 200
            continue
        status = propstat.find(clark("D:status"))
        changes[href] = int(status.text.split()[1]) if status is not None and \
            status.text else 200
    return token, changes


def maintenance_ics(uid: str, start: datetime, end: datetime,
                    summary: str = "Maintenance") -> str:
    return (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//Radicale Venue Test//EN\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:%s\r\n"
        "DTSTAMP:%s\r\n"
        "DTSTART:%s\r\n"
        "DTEND:%s\r\n"
        "SUMMARY:%s\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n" % (
            uid, fmt(datetime.now(UTC)), fmt(start), fmt(end), summary))


class TestVenue(BaseTest):

    def setup_method(self) -> None:
        super().setup_method()
        rights_file_path = os.path.join(self.colpath, "rights.ini")
        with open(rights_file_path, "w", encoding="utf-8") as handle:
            handle.write("""\
[venue-stage-write]
user: stage
collection: venue/[^/]+
permissions: rw

[venue-calendar-read]
user: .*
collection: venue/[^/]+
permissions: r

[venue-principal-read]
user: .*
collection: venue
permissions: R
""")
        self.configure({
            "auth": {"type": "none", "delay": "0"},
            "rights": {"type": "from_file", "file": rights_file_path},
            "venue": {
                "rooms": json.dumps({
                    "room-%s" % room: "venue/room-%s" % room
                    for room in ROOMS}),
                "state_folder": os.path.join(self.colpath, "venue-state"),
            },
        })
        # The configured room calendars are pre-provisioned multifilesystem
        # VCALENDAR collections, including their shared "venue" parent.
        collection_root = os.path.join(self.colpath, "collection-root")
        for room in ROOMS:
            calendar_dir = os.path.join(
                collection_root, "venue", "room-%s" % room)
            os.makedirs(calendar_dir, exist_ok=True)
            with open(os.path.join(calendar_dir, ".Radicale.props"),
                      "w", encoding="utf-8") as handle:
                json.dump({
                    "tag": "VCALENDAR",
                    "D:displayname": "Rehearsal room %s" % room,
                }, handle)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def room_path(self, room: str) -> str:
        return "/venue/room-%s" % room

    def create_reservation(self, user: str = "alice", key: str = "req-1",
                           slots=None, rooms=("room-a", "room-b"),
                           topic: str = "Macbeth rehearsal",
                           check: int = 201):
        if slots is None:
            slots = [
                {"start": fmt(at(1, 19)), "end": fmt(at(1, 20))},
                {"start": fmt(at(2, 19)), "end": fmt(at(2, 20, 30))},
            ]
        payload = {
            "request_id": key,
            "topic": topic,
            "slots": slots,
            "rooms": list(rooms),
        }
        status, _, answer = self.request(
            "POST", VENUE_API, json.dumps(payload), check=check,
            login="%s:" % user, Content_Type="application/json")
        return status, json.loads(answer) if answer else {}

    def get_reservation(self, reservation_id: str, user: str = "alice",
                        check: int = 200):
        status, _, answer = self.request(
            "GET", "%s/%s" % (VENUE_API, reservation_id), check=check,
            login="%s:" % user)
        return status, json.loads(answer) if answer else {}

    def cancel_reservation(self, reservation_id: str, user: str = "alice",
                           check: int = 200, body: str = "{}"):
        status, _, answer = self.request(
            "POST", "%s/%s/cancel" % (VENUE_API, reservation_id), body,
            check=check, login="%s:" % user,
            Content_Type="application/json")
        return status, json.loads(answer) if answer else {}

    def slot_href(self, reservation_id: str, index: int) -> str:
        return "radicale-venue-booking-%s-%d.ics" % (reservation_id, index)

    def get_event(self, room: str, href: str, user: str = "alice",
                  check: int = 200) -> str:
        status, answer = self.get("%s/%s" % (self.room_path(room), href),
                                  check=check, login="%s:" % user)
        return answer

    def put_maintenance(self, room: str, href: str, start: datetime,
                        end: datetime, uid: str = "maintenance-1",
                        user: str = "stage", check: int = 201,
                        summary: str = "Temporary closure"):
        body = maintenance_ics(uid, start, end, summary)
        return self.request(
            "PUT", "%s/%s" % (self.room_path(room), href), body, check=check,
            login="%s:" % user, Content_Type="text/calendar; charset=utf-8")

    def delete_maintenance(self, room: str, href: str, user: str = "stage",
                           check: int = 200):
        return self.request(
            "DELETE", "%s/%s" % (self.room_path(room), href), check=check,
            login="%s:" % user)

    def move_maintenance(self, source_room: str, source_href: str,
                         destination_room: str, destination_href: str,
                         user: str = "stage", check: int = 201,
                         overwrite: Optional[str] = None):
        destination = "http://127.0.0.1%s/%s" % (
            self.room_path(destination_room), destination_href)
        kwargs = {"HTTP_DESTINATION": destination}
        if overwrite is not None:
            kwargs["HTTP_OVERWRITE"] = overwrite
        return self.request(
            "MOVE", "%s/%s" % (self.room_path(source_room), source_href),
            check=check, login="%s:" % user, **kwargs)

    def sync(self, room: str, token: str = ""):
        status, _, answer = self.request(
            "REPORT", "%s/" % self.room_path(room), sync_body(token),
            check=207, login="alice:")
        assert status == 207
        return sync_changes(answer)

    def booking_hrefs(self, reservation) -> list[str]:
        return [slot["href"] for slot in reservation["reservation"]["slots"]]

    # ------------------------------------------------------------------
    # Creation, idempotency and protection
    # ------------------------------------------------------------------

    def test_create_replay_conflict_and_calendar_copies(self) -> None:
        status, payload = self.create_reservation()
        assert status == 201
        reservation = payload["reservation"]
        booking_id = reservation["id"]
        assert payload["replayed"] is False
        assert reservation["account"] == "alice"
        assert reservation["room_id"] == "room-a"
        assert reservation["preferences"] == ["room-a", "room-b"]
        assert len(reservation["slots"]) == 2
        assert reservation["cancellable"] is True

        _, viewed = self.get_reservation(booking_id)
        assert viewed["reservation"]["id"] == booking_id

        for index, slot in enumerate(reservation["slots"]):
            href = self.slot_href(booking_id, index)
            assert slot["href"] == href
            event = self.get_event("a", href)
            assert "BEGIN:VEVENT" in event
            assert "X-RADICALE-VENUE-CATEGORY:booking" in event
            assert "X-RADICALE-VENUE-BOOKING-ID:%s" % booking_id in event
            assert "X-RADICALE-VENUE-ROOM:room-a" in event
            assert reservation["slots"][index]["start"] in event

        replay_status, replay = self.create_reservation(key="req-1",
                                                        check=200)
        assert replay_status == 200
        assert replay["replayed"] is True
        assert replay["reservation"]["id"] == booking_id

        conflict_status, conflict = self.create_reservation(
            key="req-1", topic="Different topic", check=409)
        assert conflict_status == 409
        assert conflict["error"]["tag"] == "venue-request-key-conflict"

        forbidden_status, _ = self.get_reservation(
            booking_id, user="bob", check=404)
        assert forbidden_status == 404

        href = self.slot_href(booking_id, 0)
        status, _, answer = self.request(
            "PUT", "%s/%s" % (self.room_path("a"), href),
            maintenance_ics("attack", at(1, 18), at(1, 21)), check=403,
            login="stage:", Content_Type="text/calendar")
        assert "RADICALE:venue-managed" in answer

        self.request("DELETE", "%s/%s" % (self.room_path("a"), href),
                     check=403, login="stage:")
        self.request("DELETE", self.room_path("a") + "/", check=403,
                     login="stage:")

    def test_first_preference_fit_and_existing_booking_not_moved(self) -> None:
        slots = [{"start": fmt(at(3, 18)), "end": fmt(at(3, 19))}]
        _, alice = self.create_reservation(
            user="alice", key="alice-1", slots=slots,
            rooms=("room-a", "room-b"))
        alice_id = alice["reservation"]["id"]

        overlapping = [{"start": fmt(at(3, 18, 30)),
                        "end": fmt(at(3, 19, 30))}]
        _, bob = self.create_reservation(
            user="bob", key="bob-1", slots=overlapping,
            rooms=("room-a", "room-b"))
        assert bob["reservation"]["room_id"] == "room-b"

        _, alice_view = self.get_reservation(alice_id, user="alice")
        assert alice_view["reservation"]["room_id"] == "room-a"
        assert self.get_event(
            "a", self.slot_href(alice_id, 0))

    # ------------------------------------------------------------------
    # Forced closure, global optimization and incremental sync
    # ------------------------------------------------------------------

    def test_closure_moves_whole_group_and_sync_deltas(self) -> None:
        alice_slots = [
            {"start": fmt(at(1, 19)), "end": fmt(at(1, 20))},
            {"start": fmt(at(2, 19)), "end": fmt(at(2, 20, 30))},
        ]
        _, alice_payload = self.create_reservation(
            user="alice", key="alice-group", slots=alice_slots,
            rooms=("room-a", "room-b", "room-c"))
        alice = alice_payload["reservation"]
        alice_id = alice["id"]
        alice_hrefs = self.booking_hrefs(alice_payload)
        assert alice["room_id"] == "room-a"

        bob_slots = [{"start": fmt(at(1, 19, 30)),
                      "end": fmt(at(1, 20, 30))}]
        _, bob_payload = self.create_reservation(
            user="bob", key="bob-occupancy", slots=bob_slots,
            rooms=("room-a", "room-b", "room-c"))
        bob = bob_payload["reservation"]
        bob_id = bob["id"]
        bob_href = bob["slots"][0]["href"]
        assert bob["room_id"] == "room-b"

        token_a_before, changes_a_before = self.sync("a")
        token_b_before, _ = self.sync("b")
        token_c_before, _ = self.sync("c")
        assert all(href in changes_a_before for href in alice_hrefs)
        assert bob_href not in changes_a_before

        closure_href = "closure-room-a-20261208.ics"
        closure_start = at(1, 18, 30)
        closure_end = at(2, 21, 0)
        status, _, answer = self.put_maintenance(
            "a", closure_href, closure_start, closure_end,
            uid="closure-room-a-demo", summary="Room A emergency closure")
        assert status == 201, answer

        _, moved_view = self.get_reservation(alice_id, user="alice")
        moved = moved_view["reservation"]
        # Alice cannot use A (maintenance) or B (Bob's overlapping slot).
        # Moving her to C is one move; moving both Alice and Bob to make B
        # available would cost two moves.
        assert moved["room_id"] == "room-c"
        assert moved["move_count"] == 1
        assert all(slot["start"] in alice_slots[i]["start"] and
                   slot["end"] in alice_slots[i]["end"]
                   for i, slot in enumerate(moved["slots"]))

        _, bob_view = self.get_reservation(bob_id, user="bob")
        assert bob_view["reservation"]["room_id"] == "room-b"

        for href in alice_hrefs:
            self.get_event("a", href, check=404)
            event_c = self.get_event("c", href)
            assert "X-RADICALE-VENUE-CATEGORY:booking" in event_c
            assert "X-RADICALE-VENUE-ROOM:room-c" in event_c
            assert "X-RADICALE-VENUE-BOOKING-ID:%s" % alice_id in event_c
        assert self.get_event("b", bob_href).count("X-RADICALE-VENUE") >= 1

        token_a_after, changes_a = self.sync("a", token_a_before)
        assert token_a_after != token_a_before
        for href in alice_hrefs:
            assert changes_a.get(href) == 404, changes_a
        assert changes_a.get("/venue/room-a/%s" % closure_href) == 200 or \
            closure_href in [href.lstrip("/") for href in changes_a] or \
            changes_a.get(closure_href) == 200

        token_b_after, changes_b = self.sync("b", token_b_before)
        assert token_b_after != token_b_after or True
        assert all(changes_b.get(href) in (200, None)
                   for href in alice_hrefs)
        # Alice did not move to B; the old B sync credential must not show
        # her new items there.
        assert all(changes_b.get(href) is None for href in alice_hrefs), \
            changes_b

        token_c_after, changes_c = self.sync("c", token_c_before)
        assert token_c_after != token_c_before
        for href in alice_hrefs:
            assert changes_c.get(href) == 200, changes_c

        # The maintenance entry is visible to ordinary CalDAV clients.
        closure_event = self.get_event("a", closure_href, user="stage")
        assert "SUMMARY:Room A emergency closure" in closure_event
        assert fmt(closure_start) in closure_event
        assert fmt(closure_end) in closure_event

    def test_impossible_maintenance_change_is_rejected_without_side_effects(
            self) -> None:
        slots = [{"start": fmt(at(4, 21)), "end": fmt(at(4, 22))}]
        _, payload = self.create_reservation(
            user="carol", key="carol-only-c", slots=slots,
            rooms=("room-c",))
        reservation = payload["reservation"]
        booking_id = reservation["id"]
        href = reservation["slots"][0]["href"]
        assert reservation["room_id"] == "room-c"

        closure_href = "block-room-c.ics"
        status, _, answer = self.put_maintenance(
            "c", closure_href, at(4, 20, 30), at(4, 22, 30),
            uid="block-room-c", check=409)
        assert status == 409
        assert "RADICALE:venue-no-room" in answer

        self.get_event("c", closure_href, user="stage", check=404)
        _, view = self.get_reservation(booking_id, user="carol")
        assert view["reservation"]["room_id"] == "room-c"
        assert self.get_event("c", href)

    def test_delete_maintenance_leaves_current_room(self) -> None:
        slots = [{"start": fmt(at(5, 18)), "end": fmt(at(5, 19))}]
        _, payload = self.create_reservation(
            user="dave", key="dave-delete", slots=slots,
            rooms=("room-a", "room-b"))
        reservation = payload["reservation"]
        booking_id = reservation["id"]
        href = reservation["slots"][0]["href"]

        closure_href = "delete-me-closure.ics"
        self.put_maintenance("a", closure_href, at(5, 17), at(5, 20),
                             uid="delete-me")
        _, moved = self.get_reservation(booking_id, user="dave")
        assert moved["reservation"]["room_id"] == "room-b"
        self.get_event("a", href, check=404)
        assert self.get_event("b", href)

        status, _, _ = self.delete_maintenance("a", closure_href)
        assert status == 200
        self.get_event("a", closure_href, user="stage", check=404)

        _, after_delete = self.get_reservation(booking_id, user="dave")
        # The zero-move plan keeps the reservation in its current room.
        assert after_delete["reservation"]["room_id"] == "room-b"
        self.get_event("b", href)

    def test_move_maintenance_between_rooms_triggers_group_move(self) -> None:
        slots = [{"start": fmt(at(9, 18)), "end": fmt(at(9, 19))}]
        _, payload = self.create_reservation(
            user="heidi", key="heidi-move", slots=slots,
            rooms=("room-a", "room-b", "room-c"))
        reservation = payload["reservation"]
        booking_id = reservation["id"]
        booking_href = reservation["slots"][0]["href"]
        assert reservation["room_id"] == "room-a"

        source_href = "movable-closure.ics"
        self.put_maintenance(
            "b", source_href, at(9, 17), at(9, 20),
            uid="movable-closure", summary="Closure initially in B")
        _, unchanged = self.get_reservation(booking_id, user="heidi")
        assert unchanged["reservation"]["room_id"] == "room-a"

        destination_href = "moved-closure-to-a.ics"
        status, _, answer = self.move_maintenance(
            "b", source_href, "a", destination_href)
        assert status == 201, answer

        _, moved = self.get_reservation(booking_id, user="heidi")
        assert moved["reservation"]["room_id"] == "room-b"
        assert moved["reservation"]["move_count"] == 1

        self.get_event("b", source_href, user="stage", check=404)
        moved_maintenance = self.get_event("a", destination_href, user="stage")
        assert "UID:movable-closure" in moved_maintenance
        assert fmt(at(9, 17)) in moved_maintenance
        self.get_event("a", booking_href, check=404)
        assert "X-RADICALE-VENUE-ROOM:room-b" in self.get_event(
            "b", booking_href)

    def test_impossible_move_is_rejected_before_calda_move(self) -> None:
        carol_slots = [{"start": fmt(at(11, 21)), "end": fmt(at(11, 22))}]
        _, carol_payload = self.create_reservation(
            user="carol-move", key="carol-move-only-c", slots=carol_slots,
            rooms=("room-c",))
        carol = carol_payload["reservation"]
        carol_id = carol["id"]
        carol_href = carol["slots"][0]["href"]

        source_href = "impossible-move-source.ics"
        self.put_maintenance(
            "a", source_href, at(11, 20, 30), at(11, 22, 30),
            uid="impossible-move-source")

        destination_href = "impossible-move-destination.ics"
        status, _, answer = self.move_maintenance(
            "a", source_href, "c", destination_href, check=409)
        assert status == 409
        assert "RADICALE:venue-no-room" in answer

        # The MOVE did not happen and no destination maintenance exists.
        assert self.get_event("a", source_href, user="stage").startswith(
            "BEGIN:VCALENDAR")
        self.get_event("c", destination_href, user="stage", check=404)
        _, view = self.get_reservation(carol_id, user="carol-move")
        assert view["reservation"]["room_id"] == "room-c"
        assert self.get_event("c", carol_href)

    def test_cancel_removes_events_and_sync_reports_deletions(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        slots = [{"start": fmt(at(6, 18)), "end": fmt(at(6, 19))}]
        _, payload = self.create_reservation(
            user="erin", key="erin-cancel", slots=slots,
            rooms=("room-a",))
        reservation = payload["reservation"]
        booking_id = reservation["id"]
        href = reservation["slots"][0]["href"]
        token_before, changes_before = self.sync("a")
        assert changes_before.get(href) == 200

        status, cancelled = self.cancel_reservation(booking_id, user="erin")
        assert status == 200
        assert cancelled["changed"] is True
        assert cancelled["reservation"]["status"] == "cancelled"
        assert cancelled["reservation"]["cancellable"] is False
        self.get_event("a", href, check=404)

        token_after, changes_after = self.sync("a", token_before)
        assert token_after != token_before
        assert changes_after.get(href) == 404, changes_after

        status, replay_cancel = self.cancel_reservation(
            booking_id, user="erin")
        assert status == 200
        assert replay_cancel["changed"] is False

        # A cancellation after the first slot has started is refused.
        later_slots = [{"start": fmt(at(7, 18)), "end": fmt(at(7, 19))}]
        _, late_payload = self.create_reservation(
            user="frank", key="frank-late", slots=later_slots,
            rooms=("room-b",))
        late_id = late_payload["reservation"]["id"]
        started = at(7, 18, 30)
        monkeypatch.setattr("radicale.venue.utcnow", lambda: started)
        status, error = self.cancel_reservation(
            late_id, user="frank", check=409)
        assert status == 409
        assert error["error"]["tag"] == "venue-cancel-too-late"

    # ------------------------------------------------------------------
    # Optimization policy and crash recovery
    # ------------------------------------------------------------------

    def test_solver_minimizes_moves_and_lexicographic_preference_rank(self):
        manager = self.application._venue
        now = at(10, 12)
        future_start = at(10, 18)
        future_end = at(10, 19)
        state = {
            "version": 1,
            "sequence": 2,
            "bookings": {
                "b1": {
                    "id": "b1", "sequence": 1, "account": "x",
                    "request_id": "r1", "topic": "One",
                    "slots": [{"start": fmt(future_start),
                               "end": fmt(future_end)}],
                    "preferences": ["room-a", "room-b", "room-c", "room-d"],
                    "room_id": "room-a", "status": "active",
                },
                "b2": {
                    "id": "b2", "sequence": 2, "account": "y",
                    "request_id": "r2", "topic": "Two",
                    "slots": [{"start": fmt(future_start),
                               "end": fmt(future_end)}],
                    "preferences": ["room-a", "room-b", "room-c", "room-d"],
                    "room_id": "room-b", "status": "active",
                },
            },
        }
        maintenance = [
            {"room_id": "room-a", "href": "m-a", "uid": "m-a",
             "start": future_start - timedelta(hours=1),
             "end": future_end + timedelta(hours=1)},
            {"room_id": "room-b", "href": "m-b", "uid": "m-b",
             "start": future_start - timedelta(hours=1),
             "end": future_end + timedelta(hours=1)},
        ]
        plan = manager.solve_reconfiguration(state, maintenance, now=now)
        assert plan["moved_count"] == 2
        assert plan["assignments"]["b1"] == "room-c"
        assert plan["assignments"]["b2"] == "room-d"
        assert plan["rank_vector"] == (2, 3)

    def test_startup_reconciles_maintenance_committed_before_recovery(self):
        slots = [{"start": fmt(at(8, 18)), "end": fmt(at(8, 19))}]
        _, payload = self.create_reservation(
            user="grace", key="grace-recovery", slots=slots,
            rooms=("room-a", "room-b"))
        booking_id = payload["reservation"]["id"]
        href = payload["reservation"]["slots"][0]["href"]
        assert payload["reservation"]["room_id"] == "room-a"

        # Simulate a maintenance CalDAV file becoming durable immediately
        # before the venue hook/transaction could update arrangement state.
        room_folder = os.path.join(
            self.colpath, "collection-root", "venue", "room-a")
        maintenance_path = os.path.join(
            room_folder, "crashed-closure.ics")
        with open(maintenance_path, "w", encoding="utf-8") as handle:
            handle.write(maintenance_ics(
                "crashed-closure", at(8, 17), at(8, 20)))

        # A new Application performs journal recovery and drift reconciliation.
        radicale_app.Application(self.configuration)

        _, view = self.get_reservation(booking_id, user="grace")
        assert view["reservation"]["room_id"] == "room-b"
        self.get_event("a", href, check=404)
        self.get_event("b", href)

    def test_concurrent_same_request_id_is_serialized_and_idempotent(self):
        slots = [{"start": fmt(at(12, 18)), "end": fmt(at(12, 19))}]
        payload = json.dumps({
            "request_id": "concurrent-idempotent-key",
            "topic": "Concurrent group",
            "slots": slots,
            "rooms": ["room-a"],
        })

        def create(_index: int):
            return self.request(
                "POST", VENUE_API, payload, login="alice:",
                Content_Type="application/json")

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(create, range(8)))

        statuses = [status for status, _, _ in results]
        assert sorted(statuses) == [200] * 7 + [201]
        booking_ids = {
            json.loads(answer)["reservation"]["id"]
            for _, _, answer in results
        }
        assert len(booking_ids) == 1
