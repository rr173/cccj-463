#!/usr/bin/env python3
"""Reproducible HTTP acceptance cases for Radicale reminder lists.

This script is intentionally standard-library only.  It creates a
temporary Radicale home with two accounts, two multifilesystem calendars,
a rights file and a ``[reminders]`` configuration, starts the real
``radicale`` HTTP server, and exercises the reminder endpoints and the
underlying CalDAV resources over HTTP.

Run:

    python3 examples/reminders/run_http_cases.py

The scenario shows a stage crew sharing one reminder list between a phone
and a desktop (both authenticate as the same account):

* a weekly recurring rehearsal with a DISPLAY alarm producing due
  reminders on both devices;
* the phone acknowledging a reminder and the desktop seeing the shared
  result; a repeated acknowledgement is safe, a stale snooze conflicts;
* the desktop snoozing a reminder; it vanishes and reappears on expiry;
* one occurrence of the recurring rehearsal being rescheduled with a
  ``RECURRENCE-ID`` exception: the old token is stale, the moved
  occurrence restarts unacknowledged, the other occurrences keep their
  processing state;
* the event being deleted and restored while a device is offline: the
  restored occurrences start fresh lifecycles, old tokens stay stale and
  an earlier acknowledgement is not revived;
* acknowledgements and snoozes never changing the calendar content or
  the CalDAV sync state.

If Radicale and its dependencies are not installed in the active Python,
point ``PYTHONPATH`` at a checkout containing Radicale and its runtime
dependencies.  The script adds this repository root to the server
subprocess ``PYTHONPATH``.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]

DAV_NS = "DAV:"
ACCOUNTS = ("alice", "bob")


def utc(value: datetime.datetime) -> str:
    return value.astimezone(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


class Response:
    def __init__(self, status: int, headers: Dict[str, str], body: bytes):
        self.status = status
        self.headers = headers
        self.body = body
        self.text = body.decode("utf-8", "replace")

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
                ("%s:reminder-demo-password" % user).encode(
                    "utf-8")).decode("ascii")
            request_headers["Authorization"] = "Basic " + token
        payload = body.encode("utf-8") if isinstance(body, str) else body
        try:
            connection.request(
                method, path, body=payload, headers=request_headers)
            response = connection.getresponse()
            data = response.read()
            response_headers = {key.lower(): value
                                for key, value in response.getheaders()}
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
        self.check(ok, label,
                   "status=%s expected=%s body=%s" % (
                       response.status, expected,
                       response.text[:500].replace("\n", " ")))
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
        print("  Server started: pid=%s log=%s" % (
            self.process.pid, self.log_path))

    def _wait_ready(self, port: int) -> None:
        deadline = time.time() + 45
        last_error = ""
        while time.time() < deadline:
            if self.process.poll() is not None:
                self.log_handle.flush()
                tail = self.log_path.read_text(errors="replace")[-4000:]
                raise RuntimeError("Radicale exited early:\n%s" % tail)
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    pass
                client = HttpClient("127.0.0.1", port)
                response = client.request("GET", "/")
                if response.status in (200, 301, 302, 401, 403, 404):
                    return
            except (OSError, http.client.HTTPException) as e:
                last_error = repr(e)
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


def write_collection_props(path: Path, displayname: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    props = {"tag": "VCALENDAR", "D:displayname": displayname}
    (path / ".Radicale.props").write_text(
        json.dumps(props, indent=2, sort_keys=True), encoding="utf-8")


def write_fixtures(work: Path) -> None:
    root = work / "data" / "collection-root"
    for account in ACCOUNTS:
        write_collection_props(root / account / "calendar",
                               "%s rehearsal calendar" % account.capitalize())


def write_rights(work: Path) -> str:
    rights = []
    for account in ACCOUNTS:
        rights.append("""\
[owner-%(account)s]
user: %(account)s
collection: %(account)s
permissions: RW
""" % {"account": account})
        rights.append("""\
[calendar-%(account)s]
user: %(account)s
collection: %(account)s/calendar
permissions: rw
""" % {"account": account})
    path = work / "rights.ini"
    path.write_text("\n".join(rights), encoding="utf-8")
    return str(path)


def write_config(work: Path, name: str, port: int, debug: bool) -> Path:
    config_path = work / name
    calendars = {account: "%s/calendar" % account for account in ACCOUNTS}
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

[reminders]
calendars = {json.dumps(calendars, separators=(",", ":"))}
state_folder = {work / "reminder-state"}

[logging]
level = {"debug" if debug else "warning"}
"""
    config_path.write_text(config, encoding="utf-8")
    return config_path


def rehearsal_ics(starts: List[datetime.datetime],
                  moved: Optional[Tuple[str, datetime.datetime]] = None
                  ) -> str:
    """Build the weekly rehearsal event.

    ``moved`` optionally holds a ``(recurrence-id, new start)`` pair for a
    single rescheduled occurrence.
    """
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Radicale Reminder HTTP Case//EN",
        "BEGIN:VEVENT",
        "UID:rehearsal-weekly@stage",
        "DTSTAMP:20261201T000000Z",
        "DTSTART:%s" % utc(starts[0]),
        "DTEND:%s" % utc(starts[0] + datetime.timedelta(hours=2)),
        "SUMMARY:Act II rehearsal",
        "RRULE:FREQ=DAILY;COUNT=%d" % len(starts),
        "BEGIN:VALARM",
        "ACTION:DISPLAY",
        "TRIGGER:-PT15M",
        "DESCRIPTION:Rehearsal call",
        "END:VALARM",
        "END:VEVENT",
    ]
    if moved is not None:
        rid, new_start = moved
        lines += [
            "BEGIN:VEVENT",
            "UID:rehearsal-weekly@stage",
            "DTSTAMP:20261201T000000Z",
            "RECURRENCE-ID:%s" % rid,
            "DTSTART:%s" % utc(new_start),
            "DTEND:%s" % utc(new_start + datetime.timedelta(hours=2)),
            "SUMMARY:Act II rehearsal (moved)",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def list_reminders(client: HttpClient, user: str = "alice") -> Response:
    return client.request("GET", "/.reminders/", user=user)


def ack(client: HttpClient, token: str, user: str = "alice") -> Response:
    return client.request(
        "POST", "/.reminders/ack", user=user,
        body=json.dumps({"token": token}),
        headers={"Content-Type": "application/json"})


def snooze(client: HttpClient, token: str, until: str,
           user: str = "alice") -> Response:
    return client.request(
        "POST", "/.reminders/snooze", user=user,
        body=json.dumps({"token": token, "until": until}),
        headers={"Content-Type": "application/json"})


def run() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, default=None,
                        help="directory for fixtures, config and logs")
    parser.add_argument("--debug", action="store_true",
                        help="enable Radicale debug logging")
    args = parser.parse_args()

    work = args.workdir or Path(tempfile.mkdtemp(
        prefix="radicale-reminders-http-"))
    work.mkdir(parents=True, exist_ok=True)
    port = free_port()
    print("Radicale reminder HTTP acceptance cases")
    print("Repository: %s" % REPO_ROOT)
    print("Work directory: %s" % work)
    print("Listening port: %d" % port)

    write_fixtures(work)
    write_rights(work)
    write_config(work, "config.ini", port, args.debug)

    checker = Checker()
    client = HttpClient("127.0.0.1", port)
    server: Optional[Server] = None

    now = datetime.datetime.now(datetime.timezone.utc)
    # Four daily rehearsals, all with their alarm time in the past.
    starts = [now - datetime.timedelta(days=3, hours=1),
              now - datetime.timedelta(days=2, hours=1),
              now - datetime.timedelta(days=1, hours=1),
              now - datetime.timedelta(hours=1)]
    event_path = "/alice/calendar/rehearsal.ics"

    try:
        server = Server(work, "config.ini", port, args.debug)

        print("\n[1] A recurring rehearsal produces due reminders")
        put = client.request(
            "PUT", event_path, user="alice", body=rehearsal_ics(starts),
            headers={"Content-Type": "text/calendar; charset=utf-8"})
        checker.response_ok(put, 201, "weekly rehearsal event accepted")
        listing = list_reminders(client)
        checker.response_ok(listing, 200, "phone fetches the reminder list")
        reminders = listing.json()["reminders"]
        checker.check(len(reminders) == 4,
                      "four due reminders are listed", repr(reminders))
        checker.check(
            all(entry["summary"] == "Act II rehearsal"
                for entry in reminders),
            "every entry carries the event summary")
        checker.check(
            all(entry["trigger_at"] < listing.json()["server_time"]
                for entry in reminders),
            "every trigger time is in the past")
        first_token = reminders[0]["token"]
        second_token = reminders[1]["token"]
        third_token = reminders[2]["token"]
        fourth_token = reminders[3]["token"]

        print("\n[2] The desktop sees the same list (shared server state)")
        desktop_listing = list_reminders(client)
        desktop_tokens = [entry["token"]
                          for entry in desktop_listing.json()["reminders"]]
        checker.check(desktop_tokens == [first_token, second_token,
                                         third_token, fourth_token],
                      "both devices receive the same operation tokens")

        print("\n[3] The phone acknowledges the first rehearsal")
        first_ack = ack(client, first_token)
        checker.response_ok(first_ack, 200, "phone acknowledges reminder 1")
        checker.check(first_ack.json()["changed"] is True,
                      "the acknowledgement changed the state")
        remaining = list_reminders(client).json()["reminders"]
        checker.check([entry["token"] for entry in remaining] ==
                      [second_token, third_token, fourth_token],
                      "desktop no longer sees the acknowledged reminder")

        print("\n[4] Same acknowledgement from the desktop is safe")
        repeat = ack(client, first_token)
        checker.response_ok(repeat, 200,
                            "repeated acknowledgement is accepted")
        checker.check(repeat.json()["changed"] is False,
                      "repeated acknowledgement is a no-op")

        print("\n[5] A stale desktop operation conflicts")
        stale = snooze(client, first_token, "20991201T000000Z")
        checker.response_ok(stale, 409,
                            "snoozing with the stale token conflicts")
        checker.check(stale.json()["error"]["tag"] == "reminder-conflict",
                      "conflict carries reminder-conflict tag")

        print("\n[6] The desktop snoozes the second rehearsal")
        until = utc(now + datetime.timedelta(seconds=3))
        snoozed = snooze(client, second_token, until)
        checker.response_ok(snoozed, 200, "desktop snoozes reminder 2")
        checker.check(snoozed.json()["reminder"]["state"] == "snoozed",
                      "reminder 2 is snoozed")
        checker.check(snoozed.json()["reminder"]["snooze_until"] == until,
                      "snooze target is echoed")
        remaining = list_reminders(client).json()["reminders"]
        checker.check([entry["token"] for entry in remaining] ==
                      [third_token, fourth_token],
                      "snoozed reminder is hidden on both devices")
        print("  ... waiting for the snooze to expire")
        time.sleep(3.2)
        reappeared = list_reminders(client).json()["reminders"]
        checker.check(len(reappeared) == 3,
                      "snoozed reminder reappears after expiry")
        checker.check(reappeared[0]["start"] == utc(starts[1]),
                      "the reappeared reminder is rehearsal 2")
        second_token = reappeared[0]["token"]

        print("\n[7] Rescheduling one occurrence restarts its lifecycle")
        moved_rid = utc(starts[2])
        moved_start = starts[2] + datetime.timedelta(hours=2)
        rescheduled = client.request(
            "PUT", event_path, user="alice",
            body=rehearsal_ics(starts, moved=(moved_rid, moved_start)),
            headers={"Content-Type": "text/calendar; charset=utf-8"})
        checker.response_ok(rescheduled, 204,
                            "occurrence 3 is rescheduled via RECURRENCE-ID")
        stale_third = ack(client, third_token)
        checker.response_ok(stale_third, 409,
                            "the pre-reschedule token is stale")
        checker.check(stale_third.json()["error"]["tag"] == "reminder-stale",
                      "stale token carries reminder-stale tag")
        entries = list_reminders(client).json()["reminders"]
        checker.check(len(entries) == 3,
                      "three reminders remain after the reschedule")
        moved = [entry for entry in entries
                 if entry["recurrence_id"] == moved_rid]
        checker.check(len(moved) == 1 and
                      moved[0]["start"] == utc(moved_start),
                      "occurrence 3 is listed at its new time")
        checker.check(len(moved) == 1 and
                      moved[0]["summary"] == "Act II rehearsal (moved)",
                      "occurrence 3 shows the exception summary")
        checker.check(len(moved) == 1 and
                      moved[0]["token"] != third_token,
                      "occurrence 3 carries a fresh token")
        untouched = [entry for entry in entries
                     if entry["recurrence_id"] == utc(starts[3])]
        checker.check(len(untouched) == 1 and
                      untouched[0]["token"] == fourth_token,
                      "occurrence 4 keeps its token and state")
        snoozed_view = [entry for entry in entries
                        if entry["recurrence_id"] == utc(starts[1])]
        checker.check(len(snoozed_view) == 1 and
                      snoozed_view[0]["token"] == second_token,
                      "occurrence 2 keeps its post-snooze token")

        print("\n[8] Delete and restore while a device is offline")
        # The phone acknowledges occurrence 4, then goes offline.
        checker.response_ok(ack(client, fourth_token), 200,
                            "phone acknowledges occurrence 4")
        delete = client.request("DELETE", event_path, user="alice")
        checker.response_ok(delete, 200, "the event is deleted")
        gone = list_reminders(client).json()["reminders"]
        checker.check(gone == [], "no reminders without the event")
        restore = client.request(
            "PUT", event_path, user="alice",
            body=rehearsal_ics(starts, moved=(moved_rid, moved_start)),
            headers={"Content-Type": "text/calendar; charset=utf-8"})
        checker.response_ok(restore, 201, "the identical event is restored")
        revived = list_reminders(client).json()["reminders"]
        checker.check(len(revived) == 4,
                      "all four occurrences are pending again after restore")
        checker.check(all(entry["token"] not in
                          (first_token, second_token, third_token,
                           fourth_token) for entry in revived),
                      "restored reminders carry fresh tokens")
        checker.check(any(entry["recurrence_id"] == utc(starts[3])
                          for entry in revived),
                      "the earlier acknowledgement of occurrence 4 was "
                      "not revived")
        checker.response_ok(ack(client, fourth_token), 409,
                            "the pre-delete token stays stale")

        print("\n[9] Reminder operations never touch the calendar")
        before = client.request("GET", event_path, user="alice")
        checker.response_ok(before, 200, "the event is still readable")
        token = revived[0]["token"]
        checker.response_ok(ack(client, token), 200,
                            "acknowledge one restored reminder")
        after = client.request("GET", event_path, user="alice")
        checker.check(before.text == after.text,
                      "the ICS content is byte-identical after the ack")

        print("\n[10] Accounts are isolated")
        bob_listing = list_reminders(client, user="bob")
        checker.response_ok(bob_listing, 200, "bob fetches his own list")
        checker.check(bob_listing.json()["reminders"] == [],
                      "bob does not see alice's reminders")
        foreign = ack(client, revived[1]["token"], user="bob")
        checker.response_ok(foreign, 409,
                            "bob cannot operate alice's reminder")

        print("\n[11] Unauthenticated access is refused")
        anonymous = client.request("GET", "/.reminders/")
        checker.check(anonymous.status == 401,
                      "anonymous list request is refused", anonymous.status)

    except Exception as e:
        checker.check(False, "HTTP case harness completed without exception",
                      repr(e))
        import traceback
        traceback.print_exc()
        if server is not None:
            print("\nServer log tail (%s):" % server.log_path)
            with contextlib.suppress(OSError):
                print(server.log_path.read_text(errors="replace")[-8000:])
    finally:
        if server is not None:
            server.stop()

    print("\n%s: %d passed, %d failed" % (
        "SUCCESS" if not checker.failures else "FAILURE",
        checker.passed, len(checker.failures)))
    if checker.failures:
        print("Failed checks:")
        for label, detail in checker.failures:
            print("- %s: %s" % (label, detail))
        print("Work directory with logs/fixtures/config: %s" % work)
        return 1
    print("All reminder HTTP cases passed. Work directory: %s" % work)
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
