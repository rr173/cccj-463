#!/usr/bin/env python3
"""Reproducible HTTP acceptance cases for Radicale federated calendars.

This script is intentionally standard-library only.  It creates a temporary
Radicale home with multifilesystem collections and a ``from_file`` rights
file, starts the real ``radicale`` HTTP server, and exercises the federated
CalDAV endpoint over HTTP.

The headline scenario creates two readers with their own initial sync
credentials.  The rights file is then changed and the server restarted.
Reader 1 loses the high-priority stage calendar and takes over the rehearsal
candidate; reader 2 also loses rehearsal and takes over the lighting
candidate.  Both sync responses keep the original federated UID address.

Run:

    python3 examples/federation/run_http_cases.py

If Radicale and its dependencies are not installed in the active Python,
point ``PYTHONPATH`` at a checkout containing Radicale and its runtime
dependencies.  The script always adds this repository root to the server
subprocess ``PYTHONPATH``.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]

DAV_NS = "DAV:"
CAL_NS = "urn:ietf:params:xml:ns:caldav"
CS_NS = "http://calendarserver.org/ns/"
FED_TOKEN_PREFIX = "http://radicale.org/ns/federation-sync/"
NAMESPACES = {"D": DAV_NS, "C": CAL_NS, "CS": CS_NS}


def clark(prefix: str, tag: str) -> str:
    return "{%s}%s" % (NAMESPACES[prefix], tag)


def uid_href(uid: str) -> str:
    return hashlib.sha256(uid.encode("utf-8")).hexdigest() + ".ics"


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


class HttpClient:
    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port

    def request(self, method: str, path: str, *, user: Optional[str] = None,
                password: str = "federation-demo-password",
                body: Optional[str] = None,
                headers: Optional[Dict[str, str]] = None) -> Response:
        connection = http.client.HTTPConnection(
            self.host, self.port, timeout=30)
        request_headers = dict(headers or {})
        if user is not None:
            token = base64.b64encode(
                ("%s:%s" % (user, password)).encode("utf-8")).decode("ascii")
            request_headers["Authorization"] = "Basic " + token
        payload = body.encode("utf-8") if isinstance(body, str) else body
        try:
            connection.request(
                method, path, body=payload, headers=request_headers)
            response = connection.getresponse()
            data = response.read()
            headers = {key.lower(): value
                       for key, value in response.getheaders()}
            return Response(response.status, headers, data)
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


def vtimezone_lines() -> List[str]:
    return [
        "BEGIN:VTIMEZONE",
        "TZID:Europe/Berlin",
        "BEGIN:STANDARD",
        "DTSTART:19701025T030000",
        "TZOFFSETFROM:+0200",
        "TZOFFSETTO:+0100",
        "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU",
        "TZNAME:CET",
        "END:STANDARD",
        "END:VTIMEZONE",
    ]


def make_event(uid: str, start: str, end: str, summary: str,
               location: str) -> str:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Radicale Federation HTTP Case//EN",
        "CALSCALE:GREGORIAN",
        *vtimezone_lines(),
        "BEGIN:VEVENT",
        "UID:%s" % uid,
        "DTSTAMP:20261201T120000Z",
        "DTSTART;TZID=Europe/Berlin:%s" % start,
        "DTEND;TZID=Europe/Berlin:%s" % end,
        "SUMMARY:%s" % summary,
        "LOCATION:%s" % location,
        "STATUS:CONFIRMED",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "\r\n".join(lines) + "\r\n"


def write_ics(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(content)


def initial_calendars() -> List[Dict[str, Any]]:
    return [
        {
            "id": "theatre",
            "path": "/federation/theatre",
            "displayname": "Theatre Combined Calendar",
            "sources": [
                "/teams/stage",
                "/teams/rehearsal",
                "/teams/lighting",
            ],
        },
        {
            "id": "archive",
            "path": "/federation/archive",
            "displayname": "Archive Federation",
            "sources": ["/teams/archive"],
        },
        {
            "id": "deletion",
            "path": "/federation/deletion",
            "displayname": "Deletion Federation",
            "sources": ["/teams/delete-high", "/teams/delete-low"],
        },
    ]


def restored_calendars() -> List[Dict[str, Any]]:
    calendars = initial_calendars()
    theatre = calendars[0]
    theatre["sources"] = [
        "/teams/stage-mirror",
        "/teams/stage",
        "/teams/lighting",
        "/teams/rehearsal",
    ]
    return calendars


def write_fixtures(work: Path) -> Tuple[str, str, str]:
    root = work / "data" / "collection-root"
    shared_uid = "rehearsal-call@theatre.example"
    delete_uid = "delete-call@theatre.example"

    stage = root / "teams" / "stage"
    rehearsal = root / "teams" / "rehearsal"
    lighting = root / "teams" / "lighting"
    archive = root / "teams" / "archive"
    delete_high = root / "teams" / "delete-high"
    delete_low = root / "teams" / "delete-low"
    physical = root / "teams" / "physical"

    for directory, name in [
        (stage, "Stage confirmed"),
        (rehearsal, "Rehearsal temporary"),
        (lighting, "Lighting cues"),
        (archive, "Archive"),
        (delete_high, "Deletion high priority"),
        (delete_low, "Deletion low priority"),
        (physical, "Unfederated physical calendar"),
    ]:
        write_collection_props(directory, name)

    stage_event = make_event(
        shared_uid, "20261208T190000", "20261208T203000",
        "STAGE CONFIRMED - Tuesday 19:00 Berlin", "Main stage")
    rehearsal_event = make_event(
        shared_uid, "20261207T180000", "20261207T190000",
        "TEMPORARY REHEARSAL - Monday 18:00 Berlin", "Rehearsal room")
    lighting_event = make_event(
        shared_uid, "20261209T200000", "20261209T210000",
        "LIGHTING CUE - Wednesday 20:00 Berlin", "Lighting bridge")
    archive_event = make_event(
        shared_uid, "20261210T110000", "20261210T120000",
        "ARCHIVE COPY - Thursday", "Archive")
    high_event = make_event(
        delete_uid, "20261211T100000", "20261211T110000",
        "DELETE HIGH - Thursday", "High source")
    low_event = make_event(
        delete_uid, "20261212T100000", "20261212T110000",
        "DELETE LOW - Friday", "Low source")

    write_ics(stage / "stage-confirmed.ics", stage_event)
    write_ics(rehearsal / "rehearsal-temp.ics", rehearsal_event)
    write_ics(lighting / "lighting-cue.ics", lighting_event)
    write_ics(archive / "archive-call.ics", archive_event)
    write_ics(delete_high / "high.ics", high_event)
    write_ics(delete_low / "low.ics", low_event)

    # A real Radicale recurrence fixture exercises RRULE + RECURRENCE-ID
    # and a VTIMEZONE inside the winning resource.
    shutil.copyfile(
        REPO_ROOT / "radicale" / "tests" / "static" /
        "event_daily_rrule_overridden.ics",
        stage / "recurring-override.ics")

    return shared_uid, delete_uid, stage_event


def rights_initial() -> str:
    return """\
[fed-theatre]
user: reader1|reader2|reader3
collection: federation/theatre
permissions: r

[fed-archive]
user: reader1|reader2|reader3
collection: federation/archive
permissions: r

[fed-deletion]
user: reader1
collection: federation/deletion
permissions: r

[source-stage]
user: reader1|reader2|reader3
collection: teams/stage
permissions: r

[source-rehearsal]
user: reader1|reader2|reader3
collection: teams/rehearsal
permissions: r

[source-lighting]
user: reader1|reader2|reader3
collection: teams/lighting
permissions: r

[source-archive]
user: reader1|reader2|reader3
collection: teams/archive
permissions: r

[source-delete-high-reader]
user: reader1
collection: teams/delete-high
permissions: r

[source-delete-low-reader]
user: reader1
collection: teams/delete-low
permissions: r

[stage-team]
user: stage-team
collection: teams/stage
permissions: rw

[physical-team]
user: physical-team
collection: teams/physical
permissions: rw

[delete-team-high]
user: delete-team
collection: teams/delete-high
permissions: rw

[delete-team-low]
user: delete-team
collection: teams/delete-low
permissions: rw
"""


def rights_changed() -> str:
    return """\
[fed-theatre-r1]
user: reader1
collection: federation/theatre
permissions: r

[fed-theatre-r2]
user: reader2
collection: federation/theatre
permissions: r

[fed-theatre-r3]
user: reader3
collection: federation/theatre
permissions: r

[fed-archive-r1]
user: reader1
collection: federation/archive
permissions: r

[fed-deletion-r1]
user: reader1
collection: federation/deletion
permissions: r

[r1-rehearsal-only]
user: reader1
collection: teams/rehearsal
permissions: r

[r2-lighting-only]
user: reader2
collection: teams/lighting
permissions: r

[r3-stage-all-for-expiry-check]
user: reader3
collection: teams/stage
permissions: r

[stage-team]
user: stage-team
collection: teams/stage
permissions: rw

[physical-team]
user: physical-team
collection: teams/physical
permissions: rw

[delete-team-high]
user: delete-team
collection: teams/delete-high
permissions: rw

[delete-team-low]
user: delete-team
collection: teams/delete-low
permissions: rw
"""


def rights_restored() -> str:
    return rights_initial() + """
[source-stage-mirror]
user: reader1|reader2|reader3
collection: teams/stage-mirror
permissions: r

[stage-mirror-team]
user: mirror-team
collection: teams/stage-mirror
permissions: rw
"""


def write_rights_files(work: Path) -> None:
    (work / "rights.initial.ini").write_text(rights_initial(), encoding="utf-8")
    (work / "rights.changed.ini").write_text(rights_changed(), encoding="utf-8")
    (work / "rights.restored.ini").write_text(rights_restored(), encoding="utf-8")
    (work / "rights.ini").write_text(rights_initial(), encoding="utf-8")


def write_config(work: Path, name: str, port: int,
                 calendars: List[Dict[str, Any]], debug: bool) -> Path:
    config_path = work / name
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
permit_delete_collection = False
permit_overwrite_collection = False

[storage]
type = multifilesystem
filesystem_folder = {work / "data"}
max_sync_token_age = 3600

[federation]
calendars = {json.dumps(calendars, separators=(",", ":"))}
sync_token_age = 3600
state_folder = {work / "federation-state"}

[logging]
level = {"debug" if debug else "warning"}
"""
    config_path.write_text(config, encoding="utf-8")
    return config_path


def propfind_body(props: List[str]) -> str:
    prop_xml = "".join("<%s />" % prop for prop in props)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<D:propfind xmlns:D="DAV:" xmlns:C="%s" xmlns:CS="%s">'
        "<D:prop>%s</D:prop></D:propfind>" % (CAL_NS, CS_NS, prop_xml)
    )


def calendar_query_body(start: str, end: str,
                        include_data: bool = True) -> str:
    data_prop = "<C:calendar-data />" if include_data else ""
    return f"""\
<?xml version="1.0" encoding="utf-8"?>
<C:calendar-query xmlns:D="{DAV_NS}" xmlns:C="{CAL_NS}">
  <D:prop><D:getetag />{data_prop}</D:prop>
  <C:filter>
    <C:comp-filter name="VCALENDAR">
      <C:comp-filter name="VEVENT">
        <C:time-range start="{start}" end="{end}" />
      </C:comp-filter>
    </C:comp-filter>
  </C:filter>
</C:calendar-query>
"""


def multiget_body(hrefs: List[str], include_data: bool = True) -> str:
    href_xml = "".join("<D:href>%s</D:href>" % href for href in hrefs)
    data_prop = "<C:calendar-data />" if include_data else ""
    return f"""\
<?xml version="1.0" encoding="utf-8"?>
<C:calendar-multiget xmlns:D="{DAV_NS}" xmlns:C="{CAL_NS}">
  <D:prop><D:getetag />{data_prop}</D:prop>
  {href_xml}
</C:calendar-multiget>
"""


def sync_body(token: Optional[str] = None, include_data: bool = True) -> str:
    token_xml = token or ""
    data_prop = "<C:calendar-data />" if include_data else ""
    return f"""\
<?xml version="1.0" encoding="utf-8"?>
<D:sync-collection xmlns:D="{DAV_NS}" xmlns:C="{CAL_NS}">
  <D:sync-token>{token_xml}</D:sync-token>
  <D:prop><D:getetag />{data_prop}</D:prop>
</D:sync-collection>
"""


def parse_xml(response: Response) -> ET.Element:
    return ET.fromstring(response.text)


def responses(root: ET.Element) -> List[ET.Element]:
    return root.findall(clark("D", "response"))


def response_href(response_element: ET.Element) -> str:
    element = response_element.find(clark("D", "href"))
    return element.text or "" if element is not None else ""


def response_status(response_element: ET.Element) -> str:
    element = response_element.find(clark("D", "status"))
    if element is not None and element.text:
        return element.text
    status = response_element.find(".//" + clark("D", "status"))
    return status.text or "" if status is not None and status.text else ""


def response_prop_text(response_element: ET.Element, tag: str) -> str:
    element = response_element.find(".//" + tag)
    return element.text or "" if element is not None else ""


def find_response(root: ET.Element, href_suffix: str) -> Optional[ET.Element]:
    for response_element in responses(root):
        href = response_href(response_element)
        if href.endswith(href_suffix):
            return response_element
    return None


def sync_token_from(root: ET.Element) -> str:
    element = root.find(clark("D", "sync-token"))
    return (element.text or "").strip() if element is not None else ""


def has_valid_sync_error(response: Response) -> bool:
    try:
        root = parse_xml(response)
    except ET.ParseError:
        return False
    return root.find(".//" + clark("D", "valid-sync-token")) is not None


def report_sync(
    client: HttpClient, path: str, token: Optional[str], user: str
) -> Response:
    return client.request(
        "REPORT", path, user=user, body=sync_body(token),
        headers={"Content-Type": "application/xml; charset=utf-8",
                 "Depth": "0"})


def report_query(
    client: HttpClient, path: str, start: str, end: str, user: str
) -> Response:
    return client.request(
        "REPORT", path, user=user, body=calendar_query_body(start, end),
        headers={"Content-Type": "application/xml; charset=utf-8"})


def report_multiget(
    client: HttpClient, path: str, hrefs: List[str], user: str
) -> Response:
    return client.request(
        "REPORT", path, user=user, body=multiget_body(hrefs),
        headers={"Content-Type": "application/xml; charset=utf-8"})


def proppatch_readonly_body() -> str:
    return f"""\
<?xml version="1.0" encoding="utf-8"?>
<D:propertyupdate xmlns:D="{DAV_NS}">
  <D:set><D:prop><D:displayname>Hacked</D:displayname></D:prop></D:set>
</D:propertyupdate>
"""


def run() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, default=None,
                        help="directory for fixtures, config and logs")
    parser.add_argument("--debug", action="store_true",
                        help="enable Radicale debug logging")
    args = parser.parse_args()

    work = args.workdir or Path(tempfile.mkdtemp(
        prefix="radicale-federation-http-"))
    work.mkdir(parents=True, exist_ok=True)
    port = free_port()
    print("Radicale federation HTTP acceptance cases")
    print("Repository: %s" % REPO_ROOT)
    print("Work directory: %s" % work)
    print("Listening port: %d" % port)

    shared_uid, delete_uid, stage_event_text = write_fixtures(work)
    write_rights_files(work)
    write_config(work, "config.ini", port, initial_calendars(), args.debug)

    shared_href = uid_href(shared_uid)
    shared_fed_path = "/federation/theatre/%s" % shared_href
    deletion_href = uid_href(delete_uid)
    recurring_uid = "event_daily_rrule_overridden"
    recurring_href = uid_href(recurring_uid)

    checker = Checker()
    client = HttpClient("127.0.0.1", port)
    server: Optional[Server] = None
    try:
        server = Server(work, "config.ini", port, args.debug)

        print("\n[1] Collection properties and member enumeration")
        prop_response = client.request(
            "PROPFIND", "/federation/theatre/", user="reader1",
            body=propfind_body([
                "D:displayname", "D:resourcetype", "CS:getctag",
                "D:sync-token", "C:supported-calendar-component-set"]),
            headers={"Content-Type": "application/xml; charset=utf-8",
                     "Depth": "0"})
        checker.response_ok(prop_response, 207, "PROPFIND federation collection")
        root = parse_xml(prop_response)
        root_response = responses(root)[0] if responses(root) else None
        checker.check(root_response is not None, "collection response exists")
        if root_response is not None:
            href = response_href(root_response)
            checker.check(href.endswith("/federation/theatre/"),
                          "collection href belongs to federation address", href)
            resource_type = root_response.find(
                ".//" + clark("D", "resourcetype"))
            resource_children = {
                child.tag for child in resource_type
            } if resource_type is not None else set()
            checker.check(clark("C", "calendar") in resource_children and
                          clark("D", "collection") in resource_children,
                          "advertised as CalDAV calendar collection",
                          ET.tostring(resource_type, encoding="unicode")
                          if resource_type is not None else "missing")
            ctag_initial = response_prop_text(
                root_response, clark("CS", "getctag"))
            checker.check(bool(ctag_initial.startswith('"')),
                          "CS:getctag returned", ctag_initial)
            displayname = response_prop_text(
                root_response, clark("D", "displayname"))
            checker.check(displayname == "Theatre Combined Calendar",
                          "configured display name returned", displayname)
            components = ET.tostring(
                root_response.find(
                    ".//" + clark("C", "supported-calendar-component-set")),
                encoding="unicode") if root_response.find(
                    ".//" + clark("C", "supported-calendar-component-set")) is not None else ""
            checker.check('name="VEVENT"' in components,
                          "only VEVENT components advertised", components)
            initial_property_token = response_prop_text(
                root_response, clark("D", "sync-token"))
            checker.check(initial_property_token.startswith(
                "http://radicale.org/ns/federation-sync/"),
                "PROPFIND sync-token is a federation credential",
                initial_property_token)

        depth_response = client.request(
            "PROPFIND", "/federation/theatre/", user="reader1",
            body=propfind_body(["D:getetag", "D:displayname"]),
            headers={"Content-Type": "application/xml; charset=utf-8",
                     "Depth": "1"})
        checker.response_ok(depth_response, 207, "PROPFIND Depth: 1 members")
        depth_root = parse_xml(depth_response)
        shared_member = find_response(depth_root, shared_href)
        checker.check(shared_member is not None,
                      "shared UID has stable federated member href",
                      shared_href)
        etag_initial = response_prop_text(
            shared_member, clark("D", "getetag")) if shared_member else ""
        checker.check(bool(etag_initial.startswith('"')),
                      "winning resource ETag returned", etag_initial)
        recurring_member = find_response(depth_root, recurring_href)
        checker.check(recurring_member is not None,
                      "recurrence fixture is merged as another UID")

        print("\n[2] Direct GET/HEAD and whole recurring resource")
        get_response = client.request(
            "GET", shared_fed_path, user="reader1")
        checker.response_ok(get_response, 200, "GET federated VEVENT")
        checker.check(get_response.header("etag") == etag_initial,
                      "GET ETag matches PROPFIND ETag",
                      get_response.header("etag"))
        for expected in [
            shared_uid, "STAGE CONFIRMED", "20261208T190000",
            "TZID=Europe/Berlin", "BEGIN:VTIMEZONE",
        ]:
            checker.check(expected in get_response.text,
                          "GET delivers winner content: %s" % expected)
        head_response = client.request(
            "HEAD", shared_fed_path, user="reader1")
        checker.response_ok(head_response, 200, "HEAD federated VEVENT")
        checker.check(head_response.body == b"", "HEAD has no body")
        checker.check(head_response.header("etag") == etag_initial,
                      "HEAD ETag matches GET")
        root_get = client.request(
            "GET", "/federation/theatre/", user="reader1")
        checker.response_ok(root_get, 200,
                            "GET federated collection returns combined ICS")
        checker.check("text/calendar" in root_get.header("content-type"),
                      "collection GET content-type is text/calendar",
                      root_get.header("content-type"))
        checker.check("STAGE CONFIRMED" in root_get.text and
                      "RRULE:FREQ=DAILY;COUNT=5" in root_get.text,
                      "collection GET contains merged winning resources")
        recurring_get = client.request(
            "GET", "/federation/theatre/%s" % recurring_href, user="reader1")
        checker.response_ok(recurring_get, 200,
                            "GET recurring/override resource")
        for expected in (
            "RRULE:FREQ=DAILY;COUNT=5",
            "RECURRENCE-ID",
            "TZID:US/Eastern",
        ):
            checker.check(expected in recurring_get.text,
                          "whole recurrence/exception/timezone preserved: %s"
                          % expected)

        print("\n[3] Date filtering and batch reads use the same winner")
        monday_query = report_query(
            client, "/federation/theatre/",
            "20261207T000000Z", "20261208T000000Z", "reader1")
        checker.response_ok(monday_query, 207,
                            "Monday calendar-query accepted")
        monday_root = parse_xml(monday_query)
        checker.check(len(responses(monday_root)) == 0,
                      "Monday query does not return Tuesday winner "
                      "(alternate Monday is masked)",
                      "responses=%d body=%s" % (
                          len(responses(monday_root)), monday_query.text[:800]))

        tuesday_query = report_query(
            client, "/federation/theatre/",
            "20261208T000000Z", "20261209T000000Z", "reader1")
        checker.response_ok(tuesday_query, 207,
                            "Tuesday calendar-query accepted")
        tuesday_root = parse_xml(tuesday_query)
        tuesday_shared = find_response(tuesday_root, shared_href)
        checker.check(tuesday_shared is not None,
                      "Tuesday query returns winning shared UID")
        tuesday_data = response_prop_text(
            tuesday_shared, clark("C", "calendar-data")) if tuesday_shared else ""
        checker.check("STAGE CONFIRMED" in tuesday_data and
                      "TEMPORARY REHEARSAL" not in tuesday_data and
                      "LIGHTING CUE" not in tuesday_data,
                      "Tuesday query returns only priority winner")

        multiget_response = report_multiget(
            client, "/federation/theatre/", [shared_fed_path], "reader1")
        checker.response_ok(multiget_response, 207,
                            "calendar-multiget batch read")
        multiget_root = parse_xml(multiget_response)
        multiget_shared = find_response(multiget_root, shared_href)
        multiget_data = response_prop_text(
            multiget_shared, clark("C", "calendar-data")) if multiget_shared else ""
        checker.check("STAGE CONFIRMED" in multiget_data,
                      "multiget returns same winning resource")

        print("\n[4] Two readers obtain independent old sync credentials")
        r1_sync = report_sync(client, "/federation/theatre/", None, "reader1")
        checker.response_ok(r1_sync, 207, "reader1 initial sync")
        r1_root = parse_xml(r1_sync)
        token_r1 = sync_token_from(r1_root)
        checker.check(token_r1.startswith(FED_TOKEN_PREFIX),
                      "reader1 sync credential issued", token_r1)
        r1_shared = find_response(r1_root, shared_href)
        checker.check(response_prop_text(
            r1_shared, clark("D", "getetag")) == etag_initial,
            "reader1 initial sync ETag is effective view ETag")

        r2_sync = report_sync(client, "/federation/theatre/", None, "reader2")
        checker.response_ok(r2_sync, 207, "reader2 initial sync")
        r2_root = parse_xml(r2_sync)
        token_r2 = sync_token_from(r2_root)
        checker.check(bool(token_r2), "reader2 sync credential issued", token_r2)
        checker.check(token_r1 != token_r2,
                      "sync credentials are scoped to the original user")

        r3_sync = report_sync(client, "/federation/theatre/", None, "reader3")
        token_r3 = sync_token_from(parse_xml(r3_sync))
        checker.check(bool(token_r3), "reader3 expiry-check credential issued")

        archive_sync = report_sync(
            client, "/federation/archive/", None, "reader1")
        checker.response_ok(archive_sync, 207, "archive federation initial sync")
        token_archive = sync_token_from(parse_xml(archive_sync))
        checker.check(bool(token_archive),
                      "second federation calendar credential issued")

        print("\n[5] Federated address is read-only")
        put_response = client.request(
            "PUT", shared_fed_path, user="reader1",
            body=stage_event_text,
            headers={"Content-Type": "text/calendar; charset=utf-8"})
        checker.check(put_response.status in (403, 405),
                      "PUT through federation refused",
                      "status=%s" % put_response.status)
        delete_response = client.request(
            "DELETE", shared_fed_path, user="reader1")
        checker.check(delete_response.status in (403, 405),
                      "DELETE through federation refused",
                      "status=%s" % delete_response.status)
        move_response = client.request(
            "MOVE", shared_fed_path, user="reader1",
            headers={"Destination":
                     "http://127.0.0.1:%d/teams/rehearsal/moved.ics" % port,
                     "Overwrite": "F"})
        checker.check(move_response.status in (403, 405),
                      "MOVE through federation refused",
                      "status=%s" % move_response.status)
        copy_response = client.request(
            "COPY", shared_fed_path, user="reader1",
            headers={"Destination":
                     "http://127.0.0.1:%d/teams/lighting/copied.ics" % port,
                     "Overwrite": "F"})
        checker.check(copy_response.status in (403, 405),
                      "COPY through federation refused",
                      "status=%s" % copy_response.status)
        proppatch_response = client.request(
            "PROPPATCH", "/federation/theatre/", user="reader1",
            body=proppatch_readonly_body(),
            headers={"Content-Type": "application/xml; charset=utf-8"})
        checker.check(proppatch_response.status in (403, 405),
                      "PROPPATCH through federation refused",
                      "status=%s" % proppatch_response.status)
        untouched_stage = (
            work / "data" / "collection-root" / "teams" / "stage" /
            "stage-confirmed.ics").read_text(encoding="utf-8")
        checker.check("STAGE CONFIRMED" in untouched_stage and
                      "Hacked" not in untouched_stage,
                      "source calendar was not modified by federated writes")

        print("\n[6] Source deletion immediately promotes a qualified alternate")
        del_initial = report_sync(
            client, "/federation/deletion/", None, "reader1")
        checker.response_ok(del_initial, 207,
                            "deletion federation initial sync")
        del_initial_root = parse_xml(del_initial)
        token_del_high = sync_token_from(del_initial_root)
        del_high_response = find_response(del_initial_root, deletion_href)
        checker.check("DELETE HIGH" in response_prop_text(
            del_high_response, clark("C", "calendar-data")),
            "high-priority deletion candidate initially wins")

        source_delete_high = client.request(
            "DELETE", "/teams/delete-high/high.ics", user="delete-team")
        checker.check(source_delete_high.status in (200, 204),
                      "team deletes high-priority source resource",
                      "status=%s body=%s" % (
                          source_delete_high.status,
                          source_delete_high.text[:200]))
        takeover_sync = report_sync(
            client, "/federation/deletion/", token_del_high, "reader1")
        checker.response_ok(takeover_sync, 207,
                            "sync after high-source deletion")
        takeover_root = parse_xml(takeover_sync)
        del_takeover = find_response(takeover_root, deletion_href)
        checker.check(del_takeover is not None and
                      "DELETE LOW" in response_prop_text(
                          del_takeover, clark("C", "calendar-data")),
                      "low-priority alternate takes over at same UID address",
                      takeover_sync.text[:1000])
        token_del_low = sync_token_from(takeover_root)

        source_delete_low = client.request(
            "DELETE", "/teams/delete-low/low.ics", user="delete-team")
        checker.check(source_delete_low.status in (200, 204),
                      "team deletes remaining alternate",
                      "status=%s" % source_delete_low.status)
        gone_sync = report_sync(
            client, "/federation/deletion/", token_del_low, "reader1")
        checker.response_ok(gone_sync, 207, "sync after UID disappears")
        gone_root = parse_xml(gone_sync)
        gone_response = find_response(gone_root, deletion_href)
        checker.check(gone_response is not None and
                      "404" in response_status(gone_response),
                      "disappeared UID reports deletion at original "
                      "federated address", gone_sync.text[:1000])

        print("\n[7] Change rights and restart; old reader credentials survive")
        server.stop()
        server = None
        shutil.copyfile(work / "rights.changed.ini", work / "rights.ini")
        write_config(work, "config.ini", port, initial_calendars(), args.debug)
        server = Server(work, "config.ini", port, args.debug)

        r1_after = report_sync(
            client, "/federation/theatre/", token_r1, "reader1")
        checker.response_ok(r1_after, 207,
                            "reader1 old sync credential accepted after restart")
        r1_after_root = parse_xml(r1_after)
        r1_takeover = find_response(r1_after_root, shared_href)
        checker.check(r1_takeover is not None,
                      "reader1 receives same federated UID address")
        checker.check("TEMPORARY REHEARSAL" in response_prop_text(
            r1_takeover, clark("C", "calendar-data")),
            "reader1 loses stage read and sees rehearsal takeover",
            r1_after.text[:1500])
        checker.check("STAGE CONFIRMED" not in response_prop_text(
            r1_takeover, clark("C", "calendar-data")),
            "reader1 no longer receives denied stage winner")

        r2_after = report_sync(
            client, "/federation/theatre/", token_r2, "reader2")
        checker.response_ok(r2_after, 207,
                            "reader2 old sync credential accepted after restart")
        r2_after_root = parse_xml(r2_after)
        r2_takeover = find_response(r2_after_root, shared_href)
        checker.check(r2_takeover is not None,
                      "reader2 receives same federated UID address")
        checker.check("LIGHTING CUE" in response_prop_text(
            r2_takeover, clark("C", "calendar-data")),
            "reader2 loses stage+rehearsal and sees lighting takeover",
            r2_after.text[:1500])

        r1_get_after = client.request("GET", shared_fed_path, user="reader1")
        checker.check(r1_get_after.status == 200 and
                      "TEMPORARY REHEARSAL" in r1_get_after.text,
                      "reader1 direct GET follows rehearsal winner")
        r2_get_after = client.request("GET", shared_fed_path, user="reader2")
        checker.check(r2_get_after.status == 200 and
                      "LIGHTING CUE" in r2_get_after.text,
                      "reader2 direct GET follows lighting winner")

        r1_monday_after = report_query(
            client, "/federation/theatre/",
            "20261207T000000Z", "20261208T000000Z", "reader1")
        r1_monday_root = parse_xml(r1_monday_after)
        r1_monday_item = find_response(r1_monday_root, shared_href)
        checker.check(r1_monday_item is not None and
                      "TEMPORARY REHEARSAL" in response_prop_text(
                          r1_monday_item, clark("C", "calendar-data")),
                      "reader1 Monday filter now matches promoted rehearsal")
        r2_monday_after = report_query(
            client, "/federation/theatre/",
            "20261207T000000Z", "20261208T000000Z", "reader2")
        checker.check(len(responses(parse_xml(r2_monday_after))) == 0,
                      "reader2 Monday filter still excludes Wednesday winner")
        r2_wednesday_after = report_query(
            client, "/federation/theatre/",
            "20261209T000000Z", "20261210T000000Z", "reader2")
        r2_wed_root = parse_xml(r2_wednesday_after)
        r2_wed_item = find_response(r2_wed_root, shared_href)
        checker.check(r2_wed_item is not None and
                      "LIGHTING CUE" in response_prop_text(
                          r2_wed_item, clark("C", "calendar-data")),
                      "reader2 Wednesday filter matches lighting winner")

        print("\n[8] Sync credential scope and expiry")
        expired_name = token_r3.rsplit("/", 1)[-1]
        expired_record = work / "federation-state" / "sync-tokens" / (
            expired_name + ".json")
        record = json.loads(expired_record.read_text(encoding="utf-8"))
        record["expires_at"] = 0
        expired_record.write_text(json.dumps(record), encoding="utf-8")
        expired_sync = report_sync(
            client, "/federation/theatre/", token_r3, "reader3")
        checker.check(expired_sync.status == 403 and
                      has_valid_sync_error(expired_sync),
                      "expired credential gets CalDAV valid-sync-token",
                      "status=%s body=%s" % (
                          expired_sync.status, expired_sync.text[:500]))

        cross_user_sync = report_sync(
            client, "/federation/theatre/", token_r1, "reader2")
        checker.check(cross_user_sync.status == 403 and
                      has_valid_sync_error(cross_user_sync),
                      "credential cannot be used by another user",
                      "status=%s body=%s" % (
                          cross_user_sync.status, cross_user_sync.text[:500]))

        cross_calendar_sync = report_sync(
            client, "/federation/theatre/", token_archive, "reader1")
        checker.check(cross_calendar_sync.status == 403 and
                      has_valid_sync_error(cross_calendar_sync),
                      "credential cannot be used on another federated calendar",
                      "status=%s body=%s" % (
                          cross_calendar_sync.status,
                          cross_calendar_sync.text[:500]))

        malformed_sync = report_sync(
            client, "/federation/theatre/", "not-a-federation-token",
            "reader1")
        checker.check(malformed_sync.status == 403 and
                      has_valid_sync_error(malformed_sync),
                      "malformed sync credential gets valid-sync-token",
                      "status=%s body=%s" % (
                          malformed_sync.status, malformed_sync.text[:500]))

        print("\n[9] Existing physical calendar read/write/sync remains normal")
        source_prop = client.request(
            "PROPFIND", "/teams/physical/", user="physical-team",
            body=propfind_body(["D:getetag", "D:displayname"]),
            headers={"Content-Type": "application/xml; charset=utf-8",
                     "Depth": "1"})
        checker.response_ok(source_prop, 207,
                            "physical calendar PROPFIND works")
        source_put = client.request(
            "PUT", "/teams/physical/physical-write.ics", user="physical-team",
            body=make_event("physical-write@theatre.example",
                            "20261213T100000", "20261213T110000",
                            "Physical source write", "Studio"),
            headers={"Content-Type": "text/calendar; charset=utf-8"})
        checker.check(source_put.status in (201, 204),
                      "physical calendar PUT remains available",
                      "status=%s" % source_put.status)
        source_get = client.request(
            "GET", "/teams/physical/physical-write.ics",
            user="physical-team")
        checker.check(source_get.status == 200 and
                      "Physical source write" in source_get.text,
                      "physical calendar GET after PUT works",
                      "status=%s" % source_get.status)
        source_sync = report_sync(
            client, "/teams/physical/", None, "physical-team")
        checker.response_ok(source_sync, 207,
                            "physical calendar sync-collection works")
        checker.check(bool(sync_token_from(parse_xml(source_sync))),
                      "physical sync token returned")

        print("\n[10] Restart with reordered/extended sources and identical takeover")
        mirror_dir = work / "data" / "collection-root" / "teams" / \
            "stage-mirror"
        write_collection_props(mirror_dir, "Stage mirror identical")
        shutil.copyfile(
            work / "data" / "collection-root" / "teams" / "stage" /
            "stage-confirmed.ics",
            mirror_dir / "stage-confirmed.ics")
        (work / "rights.ini").write_text(rights_restored(), encoding="utf-8")
        write_config(work, "config.ini", port, restored_calendars(),
                     args.debug)
        server.stop()
        server = Server(work, "config.ini", port, args.debug)

        stable_r1 = report_sync(
            client, "/federation/theatre/", token_r1, "reader1")
        checker.response_ok(stable_r1, 207,
                            "original reader1 credential survives second restart")
        stable_r1_root = parse_xml(stable_r1)
        checker.check(sync_token_from(stable_r1_root) == token_r1,
                      "identical effective view keeps same change token")
        checker.check(len(responses(stable_r1_root)) == 0,
                      "identical-content source takeover produces no sync "
                      "changes", stable_r1.text[:1000])

        stable_r2 = report_sync(
            client, "/federation/theatre/", token_r2, "reader2")
        checker.response_ok(stable_r2, 207,
                            "original reader2 credential survives second restart")
        checker.check(len(responses(parse_xml(stable_r2))) == 0,
                      "reader2 also sees unchanged effective view")

        stable_prop = client.request(
            "PROPFIND", "/federation/theatre/", user="reader1",
            body=propfind_body(["CS:getctag", "D:getetag"]),
            headers={"Content-Type": "application/xml; charset=utf-8",
                     "Depth": "0"})
        stable_root = parse_xml(stable_prop)
        stable_root_response = responses(stable_root)[0]
        ctag_stable = response_prop_text(
            stable_root_response, clark("CS", "getctag"))
        checker.check(ctag_stable == ctag_initial,
                      "collection ctag unchanged by masked reorder and "
                      "same-content takeover",
                      "initial=%s current=%s" % (ctag_initial, ctag_stable))
        stable_member_prop = client.request(
            "PROPFIND", "/federation/theatre/", user="reader1",
            body=propfind_body(["D:getetag"]),
            headers={"Content-Type": "application/xml; charset=utf-8",
                     "Depth": "1"})
        stable_member = find_response(parse_xml(stable_member_prop),
                                      shared_href)
        stable_etag = response_prop_text(
            stable_member, clark("D", "getetag")) if stable_member else ""
        checker.check(stable_etag == etag_initial,
                      "resource ETag unchanged when identical content takes "
                      "over", "initial=%s current=%s" % (
                          etag_initial, stable_etag))
        stable_get = client.request("GET", shared_fed_path, user="reader1")
        checker.check(stable_get.status == 200 and
                      "STAGE CONFIRMED" in stable_get.text,
                      "stable federated address still serves winner")

        print("\n[11] Remove a source from configuration and rename source file")
        write_config(work, "config.ini", port, initial_calendars(),
                     args.debug)
        server.stop()
        server = Server(work, "config.ini", port, args.debug)

        removed_sync = report_sync(
            client, "/federation/theatre/", token_r1, "reader1")
        checker.response_ok(removed_sync, 207,
                            "old credential works after source-list removal")
        removed_root = parse_xml(removed_sync)
        checker.check(sync_token_from(removed_root) == token_r1 and
                      len(responses(removed_root)) == 0,
                      "removing identical mirror source leaves effective view "
                      "unchanged", removed_sync.text[:1000])

        rename_move = client.request(
            "MOVE", "/teams/stage/stage-confirmed.ics", user="stage-team:",
            headers={"Destination":
                     "http://127.0.0.1:%d/teams/stage/stage-renamed.ics"
                     % port})
        checker.check(rename_move.status in (201, 204),
                      "ordinary physical source MOVE/rename remains allowed",
                      "status=%s" % rename_move.status)

        renamed_get = client.request(
            "GET", shared_fed_path, user="reader1")
        checker.check(renamed_get.status == 200 and
                      renamed_get.header("etag") == etag_initial and
                      "STAGE CONFIRMED" in renamed_get.text,
                      "source file rename does not change federated address "
                      "or ETag", "status=%s etag=%s" % (
                          renamed_get.status, renamed_get.header("etag")))

        renamed_sync = report_sync(
            client, "/federation/theatre/", token_r1, "reader1")
        renamed_root = parse_xml(renamed_sync)
        checker.check(renamed_sync.status == 207 and
                      sync_token_from(renamed_root) == token_r1 and
                      len(responses(renamed_root)) == 0,
                      "source rename produces no federation sync changes",
                      renamed_sync.text[:1000])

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
    print("All federation HTTP cases passed. Work directory: %s" % work)
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
