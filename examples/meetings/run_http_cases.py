#!/usr/bin/env python3
"""Reproducible HTTP acceptance cases for Radicale meeting invitations.

This script is intentionally standard-library only.  It creates a temporary
Radicale home with four accounts, four multifilesystem calendars, a rights
file and a ``[meetings]`` configuration, starts the real ``radicale`` HTTP
server, and exercises the meeting endpoints and the resulting CalDAV
resources over HTTP.

Run:

    python3 examples/meetings/run_http_cases.py

The scenario shows:

* an organizer creating a meeting through the authenticated endpoint;
* organizer and invitees receiving a client-readable VEVENT;
* an invitee accepting and the organizer seeing the answer;
* a reschedule; every copy changes at the same resource address and every
  invitee becomes pending again;
* an old sync credential from a client that has not refreshed reporting the
  updated resource at the same href;
* a stale reply being rejected after the reschedule;
* direct CalDAV writes to a meeting copy being refused.

If Radicale and its dependencies are not installed in the active Python,
point ``PYTHONPATH`` at a checkout containing Radicale and its runtime
dependencies.  The script adds this repository root to the server
subprocess ``PYTHONPATH``.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]

DAV_NS = "DAV:"
CAL_NS = "urn:ietf:params:xml:ns:caldav"
NAMESPACES = {"D": DAV_NS, "C": CAL_NS}
ACCOUNTS = ("alice", "bob", "carol", "dave")
START = "20261208T180000Z"
END = "20261208T190000Z"
NEW_START = "20261209T170000Z"
NEW_END = "20261209T183000Z"


def clark(prefix: str, tag: str) -> str:
    return "{%s}%s" % (NAMESPACES[prefix], tag)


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
                ("%s:meeting-demo-password" % user).encode(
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
                               "%s personal calendar" % account.capitalize())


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

[meetings]
calendars = {json.dumps(calendars, separators=(",", ":"))}
state_folder = {work / "meeting-state"}

[logging]
level = {"debug" if debug else "warning"}
"""
    config_path.write_text(config, encoding="utf-8")
    return config_path


def sync_body(token: Optional[str]) -> str:
    token_xml = ("<D:sync-token><![CDATA[%s]]></D:sync-token>" % token
                 if token else "<D:sync-token />")
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<D:sync-collection xmlns:D="%s">'
        "<D:prop><D:getetag /></D:prop>%s</D:sync-collection>" %
        (DAV_NS, token_xml))


def parse_xml(response: Response) -> ET.Element:
    return ET.fromstring(response.text.encode("utf-8"))


def responses(root: ET.Element) -> List[ET.Element]:
    return root.findall(clark("D", "response"))


def prop_text(response: ET.Element, tag: str) -> str:
    child = response.find(".//" + clark("D", tag))
    return child.text or "" if child is not None else ""


def sync(root: ET.Element) -> Tuple[str, Dict[str, Optional[int]]]:
    token_element = root.find(clark("D", "sync-token"))
    token = token_element.text.strip() if token_element is not None else ""
    changes: Dict[str, Optional[int]] = {}
    for response in responses(root):
        href = prop_text(response, "href")
        status = response.find(clark("D", "status"))
        if status is not None and status.text and "404" in status.text:
            changes[href] = 404
        else:
            changes[href] = 200
    return token, changes


def unfolded(text: str) -> str:
    """Return calendar text with physical line folding removed."""
    return text.replace("\r\n ", "").replace("\n ", "")


def meeting_copy_path(account: str, meeting_id: str) -> str:
    return "/%s/calendar/%s.ics" % (account, meeting_id)


def create_meeting(client: HttpClient, request_key: str, summary: str,
                   start: str, end: str,
                   attendees: List[str], user: str = "alice",
                   expected: int = 201) -> Response:
    return client.request(
        "POST", "/.meetings/", user=user,
        body=json.dumps({"request_key": request_key, "summary": summary,
                         "start": start, "end": end,
                         "attendees": attendees}),
        headers={"Content-Type": "application/json"})


def reply(client: HttpClient, meeting_id: str, version: int, partstat: str,
          user: str, expected: int = 200) -> Response:
    return client.request(
        "POST", "/.meetings/%s/reply" % meeting_id, user=user,
        body=json.dumps({"version": version, "partstat": partstat}),
        headers={"Content-Type": "application/json"})


def update(client: HttpClient, meeting_id: str, version: int, summary: str,
           start: str, end: str, attendees: List[str],
           expected: int = 200) -> Response:
    return client.request(
        "POST", "/.meetings/%s/update" % meeting_id, user="alice",
        body=json.dumps({"version": version, "summary": summary,
                         "start": start, "end": end, "attendees": attendees}),
        headers={"Content-Type": "application/json"})


def run() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, default=None,
                        help="directory for fixtures, config and logs")
    parser.add_argument("--debug", action="store_true",
                        help="enable Radicale debug logging")
    args = parser.parse_args()

    work = args.workdir or Path(tempfile.mkdtemp(
        prefix="radicale-meetings-http-"))
    work.mkdir(parents=True, exist_ok=True)
    port = free_port()
    print("Radicale meeting HTTP acceptance cases")
    print("Repository: %s" % REPO_ROOT)
    print("Work directory: %s" % work)
    print("Listening port: %d" % port)

    write_fixtures(work)
    write_rights(work)
    write_config(work, "config.ini", port, args.debug)

    checker = Checker()
    client = HttpClient("127.0.0.1", port)
    server: Optional[Server] = None
    try:
        server = Server(work, "config.ini", port, args.debug)

        print("\n[1] Organizer creates a meeting")
        create = create_meeting(client, "rehearsal-invite-1",
                                "Rehearsal", START, END, ["bob", "carol"])
        checker.response_ok(create, 201, "POST /.meetings/ accepted")
        payload = create.json()
        meeting = payload["meeting"]
        meeting_id = meeting["id"]
        checker.check(meeting["version"] == 1, "new meeting has version 1")
        checker.check(meeting["status"] == "active",
                      "new meeting is active")
        checker.check(meeting["organizer"] == "alice",
                      "meeting organizer is alice")
        checker.check(meeting["role"] == "organizer",
                      "creator sees the organizer view")
        checker.check({state["account"] for state in meeting["attendees"]} ==
                      {"bob", "carol"},
                      "attendee list contains bob and carol")
        checker.check(all(state["partstat"] == "NEEDS-ACTION"
                          for state in meeting["attendees"]),
                      "all invitees start pending")

        print("\n[2] Idempotent create with the same request key")
        replay = create_meeting(client, "rehearsal-invite-1",
                                "Rehearsal", START, END,
                                ["bob", "carol"], expected=200)
        checker.response_ok(replay, 200, "same key and content replays")
        replay_payload = replay.json()
        checker.check(replay_payload["replayed"] is True,
                      "replay flag is set")
        checker.check(replay_payload["meeting"]["id"] == meeting_id,
                      "replay returns the original meeting id")
        conflict = create_meeting(
            client, "rehearsal-invite-1", "Other topic", START, END,
            ["bob", "carol"], expected=409)
        checker.response_ok(conflict, 409, "same key and new content conflicts")
        checker.check(conflict.json()["error"]["tag"] == "meeting-conflict",
                      "conflict carries meeting-conflict tag")

        print("\n[3] Client-readable copies for organizer and invitees")
        alice_before = client.request(
            "GET", meeting_copy_path("alice", meeting_id), user="alice")
        checker.response_ok(alice_before, 200,
                            "organizer's calendar contains a VEVENT")
        alice_text = unfolded(alice_before.text)
        for expected in (
            "BEGIN:VEVENT", START, "SUMMARY:Rehearsal",
            "X-RADICALE-MEETING-ID:%s" % meeting_id,
            "mailto:bob@radicale.local", "mailto:carol@radicale.local",
        ):
            checker.check(expected in alice_text,
                          "organizer copy contains %s" % expected)
        bob_before = client.request(
            "GET", meeting_copy_path("bob", meeting_id), user="bob")
        checker.response_ok(bob_before, 200,
                            "invitee calendar contains a VEVENT")
        bob_text = unfolded(bob_before.text)
        checker.check("mailto:bob@radicale.local" in bob_text,
                      "bob's copy contains bob")
        checker.check("mailto:carol@radicale.local" not in bob_text,
                      "bob's copy does not contain carol")
        checker.check("PARTSTAT=NEEDS-ACTION" in bob_text,
                      "bob's copy starts NEEDS-ACTION")
        dave_get = client.request(
            "GET", meeting_copy_path("dave", meeting_id), user="dave",
        )
        checker.check(dave_get.status == 404,
                      "non-invitee gets no copy", dave_get.status)

        print("\n[4] An old sync credential for the client that will accept")
        bob_sync_initial = client.request(
            "REPORT", "/bob/calendar/", user="bob",
            body=sync_body(None),
            headers={"Content-Type": "application/xml; charset=utf-8"})
        checker.response_ok(bob_sync_initial, 207, "bob initial sync")
        bob_token, bob_changes = sync(parse_xml(bob_sync_initial))
        checker.check(bob_changes == {meeting_copy_path("bob", meeting_id):
                                      200},
                      "initial sync reports bob's meeting copy",
                      repr(bob_changes))

        print("\n[5] Invitee accepts and the organizer sees the answer")
        accept = reply(client, meeting_id, 1, "ACCEPTED", "bob")
        checker.response_ok(accept, 200, "bob accepts version 1")
        accepted = accept.json()
        checker.check(accepted["meeting"]["attendee"]["partstat"] ==
                      "ACCEPTED", "bob's answer is ACCEPTED")
        checker.check(accepted["changed"] is True,
                      "accept changed the meeting")
        organizer_view = client.request(
            "GET", "/.meetings/%s" % meeting_id, user="alice").json()
        states = {state["account"]: state["partstat"]
                  for state in organizer_view["meeting"]["attendees"]}
        checker.check(states == {"bob": "ACCEPTED",
                                 "carol": "NEEDS-ACTION"},
                      "organizer sees bob ACCEPTED and carol pending",
                      repr(states))
        carol_view = client.request(
            "GET", "/.meetings/%s" % meeting_id, user="carol").json()
        checker.check(carol_view["meeting"]["role"] == "attendee",
                      "carol reads the attendee view")
        checker.check(carol_view["meeting"]["attendee"]["partstat"] ==
                      "NEEDS-ACTION", "carol is still pending")
        checker.check("bob" in carol_view["meeting"]["attendees"],
                      "carol sees the current invited accounts")

        print("\n[6] Same answer again changes nothing")
        same = reply(client, meeting_id, 1, "ACCEPTED", "bob")
        checker.response_ok(same, 200, "repeated answer accepted as no-op")
        checker.check(same.json()["changed"] is False,
                      "repeated answer reports changed=false")
        checker.check(same.json()["meeting"]["version"] == 1,
                      "repeated answer keeps the version")

        print("\n[7] Old sync credential is still valid before the reschedule")
        # The client that accepted has not refreshed its sync credential.
        checker.check(bob_token, "bob holds an old sync credential", bob_token)

        print("\n[8] Reschedule changes every copy and resets answers")
        update_response = update(
            client, meeting_id, 1, "Rehearsal", NEW_START, NEW_END,
            ["bob", "carol"])
        checker.response_ok(update_response, 200,
                            "organizer reschedules meeting")
        new_meeting = update_response.json()["meeting"]
        checker.check(new_meeting["version"] == 2,
                      "reschedule produces version 2")
        states = {state["account"]: state["partstat"]
                  for state in new_meeting["attendees"]}
        checker.check(states == {"bob": "NEEDS-ACTION",
                                 "carol": "NEEDS-ACTION"},
                      "every invitee is pending again", repr(states))

        for account in ("alice", "bob", "carol"):
            copy = client.request(
                "GET", meeting_copy_path(account, meeting_id), user=account)
            checker.response_ok(copy, 200,
                                "%s's copy is at the same address" % account)
            copy_text = unfolded(copy.text)
            checker.check(NEW_START in copy_text,
                          "%s's copy shows the new UTC time" % account,
                          copy_text[:300])
            checker.check("PARTSTAT=NEEDS-ACTION" in copy_text,
                          "%s's copy is pending again" % account)

        print("\n[9] Old sync credential sees the rescheduled copy")
        bob_sync_after = client.request(
            "REPORT", "/bob/calendar/", user="bob",
            body=sync_body(bob_token),
            headers={"Content-Type": "application/xml; charset=utf-8"})
        checker.response_ok(bob_sync_after, 207,
                            "old sync credential is accepted")
        new_token, changes = sync(parse_xml(bob_sync_after))
        checker.check(changes == {meeting_copy_path("bob", meeting_id): 200},
                      "old sync credential reports the new meeting time",
                      repr(changes))
        checker.check(new_token != bob_token,
                      "sync credential advanced after the change")
        bob_after = client.request(
            "GET", meeting_copy_path("bob", meeting_id), user="bob")
        checker.check(NEW_START in unfolded(bob_after.text),
                      "client reads the new time at the old address")

        print("\n[10] Stale answers are rejected after the reschedule")
        stale = reply(client, meeting_id, 1, "ACCEPTED", "bob", expected=409)
        checker.response_ok(stale, 409,
                            "answer for the old version is rejected")
        checker.check(stale.json()["error"]["tag"] ==
                      "meeting-version-rejected",
                      "stale answer carries meeting-version-rejected")
        current = reply(client, meeting_id, 2, "ACCEPTED", "bob")
        checker.response_ok(current, 200, "answer for the new version is kept")
        checker.check(current.json()["meeting"]["attendee"]["partstat"] ==
                      "ACCEPTED", "new-version answer is ACCEPTED")

        print("\n[11] Direct CalDAV writes to copies are refused")
        copy_path = meeting_copy_path("bob", meeting_id)
        copy_text = client.request("GET", copy_path, user="bob").text
        put_attempt = client.request(
            "PUT", copy_path, user="bob", body=copy_text,
            headers={"Content-Type": "text/calendar; charset=utf-8"})
        checker.check(put_attempt.status == 403,
                      "PUT of a meeting copy is refused",
                      put_attempt.status)
        delete_attempt = client.request(
            "DELETE", copy_path, user="bob")
        checker.check(delete_attempt.status == 403,
                      "DELETE of a meeting copy is refused",
                      delete_attempt.status)
        overwrite_attempt = client.request(
            "PUT", "/bob/calendar/", user="bob", body=copy_text,
            headers={"Content-Type": "text/calendar; charset=utf-8"})
        checker.check(overwrite_attempt.status == 403,
                      "collection overwrite holding a copy is refused",
                      overwrite_attempt.status)

        print("\n[12] Ordinary events in the same calendar still work")
        plain_event = "\r\n".join([
            "BEGIN:VCALENDAR", "VERSION:2.0",
            "PRODID:-//Radicale Meeting HTTP Case//EN",
            "BEGIN:VEVENT", "UID:plain-event@example",
            "DTSTAMP:20261201T120000Z",
            "DTSTART:20261215T180000Z", "DTEND:20261215T190000Z",
            "SUMMARY:Plain event", "END:VEVENT", "END:VCALENDAR", "",
        ])
        plain_put = client.request(
            "PUT", "/bob/calendar/plain-event.ics", user="bob",
            body=plain_event,
            headers={"Content-Type": "text/calendar; charset=utf-8"})
        checker.response_ok(plain_put, 201, "plain event PUT accepted")
        plain_get = client.request(
            "GET", "/bob/calendar/plain-event.ics", user="bob")
        checker.response_ok(plain_get, 200, "plain event GET accepted")
        checker.check("Plain event" in plain_get.text,
                      "plain event content is readable")
        plain_delete = client.request(
            "DELETE", "/bob/calendar/plain-event.ics", user="bob")
        checker.response_ok(plain_delete, 200, "plain event DELETE accepted")

        print("\n[13] Cancel removes copies but keeps the meeting record")
        cancel = client.request(
            "POST", "/.meetings/%s/cancel" % meeting_id, user="alice",
            body=json.dumps({"version": 2}),
            headers={"Content-Type": "application/json"})
        checker.response_ok(cancel, 200, "organizer cancels the meeting")
        cancelled = cancel.json()["meeting"]
        checker.check(cancelled["status"] == "cancelled",
                      "cancelled status is persisted")
        checker.check(cancelled["version"] == 3,
                      "cancel produces version 3")
        for account in ("alice", "bob", "carol"):
            copy = client.request(
                "GET", meeting_copy_path(account, meeting_id), user=account)
            checker.check(copy.status == 404,
                          "%s's copy is removed" % account, copy.status)
        final_view = client.request(
            "GET", "/.meetings/%s" % meeting_id, user="alice")
        checker.response_ok(final_view, 200,
                            "organizer can still read the cancelled meeting")
        checker.check(final_view.json()["meeting"]["status"] == "cancelled",
                      "cancelled status remains queryable")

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
    print("All meeting HTTP cases passed. Work directory: %s" % work)
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
