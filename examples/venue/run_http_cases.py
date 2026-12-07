#!/usr/bin/env python3
"""Reproducible HTTP acceptance case for Radicale theatre venue booking.

This standard-library-only script creates a temporary Radicale home with
three dedicated rehearsal-room calendars, starts the real Radicale HTTP
server, and exercises:

* idempotent group reservation creation with ordered room preferences;
* CalDAV clients reading one VEVENT per slot in the assigned room;
* a stage maintenance PUT that closes room A and makes the whole Alice
  group move to room C after the optimizer chooses the minimum-move plan;
* CalDAV ``sync-collection`` deltas proving old room-A items are removed
  and new room-C items appear;
* rejection of a maintenance change that cannot preserve every booking;
* cancellation and its incremental-sync deletion;
* deletion of the maintenance entry without needlessly moving the booking
  again;
* a server restart with the same work directory and consistent state.

Run:

    python3 examples/venue/run_http_cases.py

Use ``--workdir /tmp/venue-case`` to keep the generated configuration,
calendars, venue state and server log.  The script adds the repository root
to the subprocess ``PYTHONPATH``; install Radicale's runtime dependencies
in the active Python if they are not already available.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]
UTC = timezone.utc
DAV_NS = "DAV:"
ROOMS = ("room-a", "room-b", "room-c")
STAGE_USER = "stage"
DEMO_PASSWORD = "venue-demo-password"


def clark(prefix: str, tag: str) -> str:
    namespaces = {"D": DAV_NS}
    return "{%s}%s" % (namespaces[prefix], tag)


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def at(days: int, hour: int, minute: int = 0) -> datetime:
    return (datetime.now(UTC) + timedelta(days=days)).replace(
        hour=hour, minute=minute, second=0, microsecond=0)


def stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


class Response:
    def __init__(self, status: int, headers: Dict[str, str], body: bytes):
        self.status = status
        self.headers = headers
        self.body = body
        self.text = body.decode("utf-8", "replace")

    def header(self, name: str) -> str:
        return self.headers.get(name.lower(), "")

    def json(self) -> Dict[str, object]:
        return json.loads(self.text)


class HttpClient:
    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port

    def request(self, method: str, path: str, *, user: Optional[str] = None,
                body: Optional[str] = None,
                headers: Optional[Dict[str, str]] = None) -> Response:
        connection = http.client.HTTPConnection(
            self.host, self.port, timeout=30)
        request_headers = dict(headers or {})
        if user is not None:
            token = base64.b64encode(
                ("%s:%s" % (user, DEMO_PASSWORD)).encode("utf-8")).decode()
            request_headers["Authorization"] = "Basic " + token
        payload = body.encode("utf-8") if isinstance(body, str) else body
        try:
            connection.request(method, path, body=payload,
                               headers=request_headers)
            response = connection.getresponse()
            data = response.read()
            response_headers = {
                key.lower(): value for key, value in response.getheaders()}
            return Response(response.status, response_headers, data)
        finally:
            connection.close()


class Checker:
    def __init__(self) -> None:
        self.passed = 0
        self.failures: List[Tuple[str, str]] = []

    def check(self, condition: bool, label: str, detail: str = "") -> bool:
        if condition:
            self.passed += 1
            print("  PASS  %s" % label)
            return True
        self.failures.append((label, detail))
        print("  FAIL  %s%s" % (label, (" -- " + detail) if detail else ""))
        return False

    def response_ok(self, response: Response, expected: int,
                    label: str) -> bool:
        ok = response.status == expected
        self.check(
            ok, label,
            "status=%s expected=%s body=%s" % (
                response.status, expected, response.text[:700].replace("\n", " ")))
        return ok


class Server:
    def __init__(self, work: Path, config_name: str, port: int,
                 debug: bool):
        self.work = work
        self.config_path = work / config_name
        self.log_path = work / ("server-%s.log" % config_name.replace(
            ".ini", ""))
        self.log_handle = open(self.log_path, "wb")
        env = os.environ.copy()
        python_path = [str(REPO_ROOT)]
        if env.get("PYTHONPATH"):
            python_path.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(python_path)
        self.process = subprocess.Popen(
            [sys.executable, "-m", "radicale", "-C", str(self.config_path)],
            cwd=str(REPO_ROOT), env=env, stdout=self.log_handle,
            stderr=subprocess.STDOUT)
        self._wait_ready(port)
        print("  Server started: pid=%s log=%s" % (self.process.pid,
                                                   self.log_path))

    def _wait_ready(self, port: int) -> None:
        deadline = time.time() + 45
        last_error = ""
        while time.time() < deadline:
            if self.process.poll() is not None:
                self.log_handle.flush()
                tail = self.log_path.read_text(errors="replace")[-5000:]
                raise RuntimeError("Radicale exited early:\n%s" % tail)
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    pass
                response = HttpClient("127.0.0.1", port).request("GET", "/")
                if response.status in (200, 301, 302, 401, 403, 404):
                    return
            except (OSError, http.client.HTTPException) as exc:
                last_error = repr(exc)
            time.sleep(0.2)
        raise RuntimeError("Radicale did not become ready: %s" % last_error)

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
        self.log_handle.close()


def write_fixtures(work: Path) -> None:
    root = work / "data" / "collection-root"
    for room in ROOMS:
        calendar_dir = root / "venue" / room
        calendar_dir.mkdir(parents=True, exist_ok=True)
        props = {"tag": "VCALENDAR",
                 "D:displayname": "Theatre %s" % room.upper()}
        (calendar_dir / ".Radicale.props").write_text(
            json.dumps(props, indent=2, sort_keys=True), encoding="utf-8")


def write_rights(work: Path) -> Path:
    rights_path = work / "rights.ini"
    rights_path.write_text("""\
# Stage management may write maintenance entries in every dedicated room.
[venue-stage-maintenance]
user: stage
collection: venue/[^/]+
permissions: rw

# Existing CalDAV clients and local applicants may read room calendars.
[venue-calendar-read]
user: .*
collection: venue/[^/]+
permissions: r

[venue-principal-read]
user: .*
collection: venue
permissions: R

# Let Radicale create the empty login principal used by the demo accounts.
# This does not grant access to the dedicated venue calendars; the earlier
# venue rules are the first matching rules for those collection paths.
[demo-user-principals]
user: .+
collection: {user}
permissions: RW
""", encoding="utf-8")
    return rights_path


def write_config(work: Path, port: int, debug: bool) -> Path:
    config_path = work / "config.ini"
    rooms = {room: "venue/%s" % room for room in ROOMS}
    config = f"""\
[server]
hosts = 127.0.0.1:{port}
max_connections = 16
timeout = 30

[encoding]
request = utf-8
stock = utf-8

[auth]
type = none
delay = 0

[rights]
type = from_file
file = {work / "rights.ini"}

[storage]
type = multifilesystem
filesystem_folder = {work / "data"}
max_sync_token_age = 3600

[venue]
rooms = {json.dumps(rooms, separators=(",", ":"))}
state_folder = {work / "venue-state"}

[logging]
level = {"debug" if debug else "warning"}
"""
    config_path.write_text(config, encoding="utf-8")
    return config_path


def maintenance_ics(uid: str, start: datetime, end: datetime,
                    summary: str) -> str:
    return (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//Theatre Venue HTTP Case//EN\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:%s\r\n"
        "DTSTAMP:%s\r\n"
        "DTSTART:%s\r\n"
        "DTEND:%s\r\n"
        "SUMMARY:%s\r\n"
        "LOCATION:Venue room maintenance\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n" % (
            uid, stamp(datetime.now(UTC)), stamp(start), stamp(end), summary))


def sync_body(token: str = "") -> str:
    token_xml = ("<D:sync-token><![CDATA[%s]]></D:sync-token>" % token
                 if token else "<D:sync-token />")
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<D:sync-collection xmlns:D="%s">'
        "<D:prop><D:getetag /></D:prop>%s</D:sync-collection>" %
        (DAV_NS, token_xml))


def sync_collection(client: HttpClient, room_path: str,
                    token: str = "") -> Tuple[str, Dict[str, int]]:
    response = client.request(
        "REPORT", room_path, user="alice", body=sync_body(token),
        headers={"Content-Type": "application/xml; charset=utf-8"})
    if response.status != 207:
        raise RuntimeError("sync-collection failed: %s %s" %
                           (response.status, response.text[:1000]))
    root = ET.fromstring(response.text.encode("utf-8"))
    token_element = root.find(clark("D", "sync-token"))
    next_token = token_element.text.strip() if token_element is not None and \
        token_element.text else ""
    changes: Dict[str, int] = {}
    for response_element in root.findall(clark("D", "response")):
        href_element = response_element.find(clark("D", "href"))
        raw_href = href_element.text if href_element is not None else ""
        href = raw_href.rstrip("/").split("/")[-1] or raw_href
        status_element = response_element.find(clark("D", "status"))
        if status_element is not None and status_element.text and \
                " 404" in status_element.text:
            changes[href] = 404
            continue
        propstat = response_element.find(clark("D", "propstat"))
        if propstat is None:
            changes[href] = 200
            continue
        status = propstat.find(clark("D", "status"))
        changes[href] = int(status.text.split()[1]) if status is not None and \
            status.text else 200
    return next_token, changes


def venue_post(client: HttpClient, path: str, payload: Dict[str, object],
               user: str = "alice") -> Response:
    return client.request(
        "POST", path, user=user, body=json.dumps(payload, ensure_ascii=False),
        headers={"Content-Type": "application/json; charset=utf-8"})


def event_get(client: HttpClient, room: str, href: str,
              user: str = "alice") -> Response:
    room_path = room if room.startswith("room-") else "room-%s" % room
    return client.request("GET", "/venue/%s/%s" % (room_path, href), user=user)


def run() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, default=None,
                        help="directory for fixtures, config and logs")
    parser.add_argument("--debug", action="store_true",
                        help="enable Radicale debug logging")
    args = parser.parse_args()

    work = args.workdir or Path(tempfile.mkdtemp(
        prefix="radicale-venue-http-"))
    work.mkdir(parents=True, exist_ok=True)
    port = free_port()
    print("Radicale theatre venue HTTP acceptance case")
    print("Repository: %s" % REPO_ROOT)
    print("Work directory: %s" % work)
    print("Listening port: %d" % port)

    write_fixtures(work)
    write_rights(work)
    write_config(work, port, args.debug)

    checker = Checker()
    client = HttpClient("127.0.0.1", port)
    server: Optional[Server] = None
    try:
        server = Server(work, "config.ini", port, args.debug)

        print("\n[1] Alice submits a two-slot group with room preferences")
        anonymous = client.request("GET", "/.venue/reservations")
        checker.response_ok(anonymous, 401,
                            "venue API requires an authenticated login")
        alice_slots = [
            {"start": stamp(at(1, 19)), "end": stamp(at(1, 20))},
            {"start": stamp(at(2, 19)), "end": stamp(at(2, 20, 30))},
        ]
        alice_payload = {
            "request_id": "venue-case-alice-group-001",
            "topic": "《暴风雨》全组联排",
            "slots": alice_slots,
            "rooms": ["room-a", "room-b", "room-c"],
        }
        created = venue_post(client, "/.venue/reservations", alice_payload,
                             "alice")
        checker.response_ok(created, 201, "POST reservation returns 201")
        alice = created.json()["reservation"]
        alice_id = alice["id"]
        alice_hrefs = [slot["href"] for slot in alice["slots"]]
        checker.check(alice["room_id"] == "room-a",
                      "first preference room-a is assigned",
                      str(alice.get("room_id")))
        checker.check(len(alice_hrefs) == 2, "one calendar item per slot")
        checker.check(alice["cancellable"] is True,
                      "future reservation is cancellable")
        checker.check(all(slot["start"] in alice_slots[i]["start"] and
                          slot["end"] in alice_slots[i]["end"]
                          for i, slot in enumerate(alice["slots"])),
                      "normalized UTC slots are returned unchanged")

        print("\n[2] Same account/request ID replays; changed content conflicts")
        replay = venue_post(client, "/.venue/reservations", alice_payload,
                            "alice")
        checker.response_ok(replay, 200, "identical retry returns 200")
        replay_body = replay.json()
        checker.check(replay_body.get("replayed") is True,
                      "replay flag is true")
        checker.check(replay_body["reservation"]["id"] == alice_id,
                      "retry returns the same reservation ID")
        changed = dict(alice_payload, topic="Different topic")
        conflict = venue_post(client, "/.venue/reservations", changed,
                              "alice")
        checker.response_ok(conflict, 409, "different request content is 409")
        checker.check(conflict.json()["error"]["tag"] ==
                      "venue-request-key-conflict",
                      "machine-readable request-key conflict tag")

        print("\n[3] Bob occupies room-b at a time overlapping Alice's "
              "alternative room-b slot")
        bob_slots = [{"start": stamp(at(1, 19, 30)),
                      "end": stamp(at(1, 20, 30))}]
        bob_payload = {
            "request_id": "venue-case-bob-occupancy-001",
            "topic": "配乐组排练",
            "slots": bob_slots,
            "rooms": ["room-a", "room-b", "room-c"],
        }
        bob_created = venue_post(client, "/.venue/reservations", bob_payload,
                                 "bob")
        checker.response_ok(bob_created, 201, "Bob reservation created")
        bob = bob_created.json()["reservation"]
        bob_id = bob["id"]
        bob_href = bob["slots"][0]["href"]
        checker.check(bob["room_id"] == "room-b",
                      "Bob skips occupied room-a and takes room-b",
                      str(bob.get("room_id")))

        print("\n[4] Capture incremental sync credentials before closure")
        token_a0, changes_a0 = sync_collection(client, "/venue/room-a/")
        token_b0, changes_b0 = sync_collection(client, "/venue/room-b/")
        token_c0, changes_c0 = sync_collection(client, "/venue/room-c/")
        checker.check(all(href in changes_a0 for href in alice_hrefs),
                      "initial room-a sync contains Alice items")
        checker.check(changes_b0.get(bob_href) == 200,
                      "initial room-b sync contains Bob item")
        checker.check(bool(token_a0 and token_b0 and token_c0),
                      "sync tokens are issued for all rooms")

        print("\n[5] Reservation items and venue calendars are CalDAV-protected")
        attack_href = alice_hrefs[0]
        attack_put = client.request(
            "PUT", "/venue/room-a/%s" % attack_href, user=STAGE_USER,
            body=maintenance_ics("attack-booking", at(1, 18), at(1, 21),
                                 "Attack"),
            headers={"Content-Type": "text/calendar; charset=utf-8"})
        checker.response_ok(attack_put, 403,
                            "direct PUT to a reservation item is refused")
        checker.check("RADICALE:venue-managed" in attack_put.text,
                      "refusal uses RADICALE:venue-managed error")
        delete_calendar = client.request(
            "DELETE", "/venue/room-a/", user=STAGE_USER)
        checker.response_ok(delete_calendar, 403,
                            "deleting a dedicated venue calendar is refused")

        print("\n[6] Stage PUTs a room-A closure covering both Alice slots")
        closure_href = "maintenance-room-a-closure.ics"
        closure_start = at(1, 18, 30)
        closure_end = at(2, 21, 0)
        closure_put = client.request(
            "PUT", "/venue/room-a/%s" % closure_href, user=STAGE_USER,
            body=maintenance_ics("maintenance-room-a-closure-demo",
                                 closure_start, closure_end,
                                 "Room A emergency closure"),
            headers={"Content-Type": "text/calendar; charset=utf-8"})
        checker.response_ok(closure_put, 201,
                            "maintenance PUT is accepted with stage write rights")

        alice_moved_response = client.request(
            "GET", "/.venue/reservations/%s" % alice_id, user="alice")
        checker.response_ok(alice_moved_response, 200,
                            "Alice can query her current arrangement")
        alice_now = alice_moved_response.json()["reservation"]
        checker.check(alice_now["room_id"] == "room-c",
                      "Alice's whole group moves to room-c",
                      "room=%s" % alice_now.get("room_id"))
        checker.check(alice_now["move_count"] == 1,
                      "the optimal plan moves Alice once")

        bob_now = client.request(
            "GET", "/.venue/reservations/%s" % bob_id, user="bob").json()[
                "reservation"]
        checker.check(bob_now["room_id"] == "room-b",
                      "Bob is not moved: one move beats moving the chain")

        for href in alice_hrefs:
            old_event = event_get(client, "a", href)
            checker.check(old_event.status == 404,
                          "old room-a item removed: %s" % href)
            new_event = event_get(client, "c", href)
            checker.response_ok(new_event, 200,
                                "moved item visible in room-c: %s" % href)
            checker.check("X-RADICALE-VENUE-CATEGORY:booking" in new_event.text,
                          "moved event retains booking marker")
            checker.check("X-RADICALE-VENUE-ROOM:room-c" in new_event.text,
                          "moved event records current room-c")
            checker.check(alice_id in new_event.text,
                          "moved event retains reservation ID")
        bob_event = event_get(client, "b", bob_href, user="stage")
        checker.response_ok(bob_event, 200, "Bob's room-b event remains")

        closure_event = event_get(client, "a", closure_href, user=STAGE_USER)
        checker.response_ok(closure_event, 200,
                            "maintenance entry remains readable in room-a")
        checker.check(stamp(closure_start) in closure_event.text and
                      stamp(closure_end) in closure_event.text,
                      "maintenance interval is stored as UTC half-open times")

        print("\n[7] Verify CalDAV incremental sync across the move")
        token_a1, changes_a1 = sync_collection(
            client, "/venue/room-a/", token_a0)
        checker.check(token_a1 != token_a0, "room-a sync token advances")
        for href in alice_hrefs:
            checker.check(changes_a1.get(href) == 404,
                          "room-a delta reports old Alice item deleted: %s" %
                          href, str(changes_a1.get(href)))
        checker.check(changes_a1.get(closure_href) == 200,
                      "room-a delta reports the new maintenance item",
                      str(changes_a1))

        _, changes_b1 = sync_collection(client, "/venue/room-b/", token_b0)
        checker.check(all(changes_b1.get(href) is None for href in alice_hrefs),
                      "room-b delta has no Alice items because she did not "
                      "move there", str(changes_b1))

        token_c1, changes_c1 = sync_collection(
            client, "/venue/room-c/", token_c0)
        checker.check(token_c1 != token_c0, "room-c sync token advances")
        for href in alice_hrefs:
            checker.check(changes_c1.get(href) == 200,
                          "room-c delta reports moved Alice item added: %s" %
                          href, str(changes_c1.get(href)))

        print("\n[8] An impossible maintenance change is rejected atomically")
        carol_slots = [{"start": stamp(at(4, 21)),
                        "end": stamp(at(4, 22))}]
        carol_created = venue_post(client, "/.venue/reservations", {
            "request_id": "venue-case-carol-c-only-001",
            "topic": "独幕剧排练",
            "slots": carol_slots,
            "rooms": ["room-c"],
        }, user="carol")
        checker.response_ok(carol_created, 201, "Carol books room-c only")
        carol = carol_created.json()["reservation"]
        carol_id = carol["id"]
        carol_href = carol["slots"][0]["href"]

        blocked_href = "maintenance-room-c-impossible.ics"
        blocked_put = client.request(
            "PUT", "/venue/room-c/%s" % blocked_href, user=STAGE_USER,
            body=maintenance_ics("maintenance-room-c-impossible",
                                 at(4, 20, 30), at(4, 22, 30),
                                 "Impossible room-C closure"),
            headers={"Content-Type": "text/calendar; charset=utf-8"})
        checker.response_ok(blocked_put, 409,
                            "maintenance that cannot preserve Carol is 409")
        checker.check("RADICALE:venue-no-room" in blocked_put.text,
                      "rejection carries venue-no-room error")
        blocked_get = event_get(client, "c", blocked_href, user=STAGE_USER)
        checker.check(blocked_get.status == 404,
                      "rejected maintenance entry was not stored")
        carol_after = client.request(
            "GET", "/.venue/reservations/%s" % carol_id, user="carol").json()[
                "reservation"]
        checker.check(carol_after["room_id"] == "room-c",
                      "Carol's reservation remains in room-c")
        carol_event = event_get(client, "c", carol_href, user="carol")
        checker.response_ok(carol_event, 200,
                            "Carol's calendar item remains after rejection")

        print("\n[9] Bob cancels before his first slot; sync removes the item")
        cancel_bob = venue_post(
            client, "/.venue/reservations/%s/cancel" % bob_id, {}, "bob")
        checker.response_ok(cancel_bob, 200, "Bob cancellation accepted")
        cancel_body = cancel_bob.json()
        checker.check(cancel_body.get("changed") is True,
                      "cancellation reports a state change")
        checker.check(cancel_body["reservation"]["status"] == "cancelled",
                      "Bob reservation status is cancelled")
        bob_old_event = event_get(client, "b", bob_href, user="bob")
        checker.check(bob_old_event.status == 404,
                      "Bob's room-b event is deleted")
        _, changes_b_cancel = sync_collection(
            client, "/venue/room-b/", token_b0)
        checker.check(changes_b_cancel.get(bob_href) == 404,
                      "room-b incremental sync reports Bob deletion",
                      str(changes_b_cancel.get(bob_href)))

        print("\n[10] Deleting the room-A closure leaves Alice in her "
              "current room")
        delete_closure = client.request(
            "DELETE", "/venue/room-a/%s" % closure_href, user=STAGE_USER)
        checker.response_ok(delete_closure, 200,
                            "maintenance deletion accepted")
        closure_after_delete = event_get(client, "a", closure_href,
                                         user=STAGE_USER)
        checker.check(closure_after_delete.status == 404,
                      "deleted maintenance entry is absent")
        alice_after_delete = client.request(
            "GET", "/.venue/reservations/%s" % alice_id, user="alice").json()[
                "reservation"]
        checker.check(alice_after_delete["room_id"] == "room-c",
                      "minimum-move policy leaves Alice in room-c after "
                      "maintenance deletion")
        _, changes_a_delete = sync_collection(
            client, "/venue/room-a/", token_a1)
        checker.check(changes_a_delete.get(closure_href) == 404,
                      "room-a incremental sync reports maintenance deletion",
                      str(changes_a_delete.get(closure_href)))

        print("\n[11] Restart Radicale from the same work directory")
        old_server = server
        assert old_server is not None
        old_server.stop()
        server = Server(work, "config.ini", port, args.debug)
        alice_restart = client.request(
            "GET", "/.venue/reservations/%s" % alice_id, user="alice")
        checker.response_ok(alice_restart, 200,
                            "Alice state survives restart")
        alice_restart_view = alice_restart.json()["reservation"]
        checker.check(alice_restart_view["room_id"] == "room-c",
                      "Alice remains assigned to room-c after restart")
        for href in alice_hrefs:
            restart_event = event_get(client, "c", href, user="alice")
            checker.check(restart_event.status == 200,
                          "Alice room-c event survives restart: %s" % href)
        carol_restart = client.request(
            "GET", "/.venue/reservations/%s" % carol_id, user="carol")
        checker.response_ok(carol_restart, 200,
                            "Carol state survives restart")
        checker.check(carol_restart.json()["reservation"]["room_id"] ==
                      "room-c", "Carol remains in room-c after restart")

    finally:
        if server is not None:
            server.stop()

    print("\n%s: %d passed, %d failed" % (
        "SUCCESS" if not checker.failures else "FAILURE",
        checker.passed, len(checker.failures)))
    if checker.failures:
        print("Failures:")
        for label, detail in checker.failures:
            print(" - %s: %s" % (label, detail))
        print("Server log: %s" % (work / "server-config.log"))
        return 1
    print("Work directory retained at: %s" % work)
    print("Server log: %s" % (work / "server-config.log"))
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
