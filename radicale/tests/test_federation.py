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

"""In-process tests for read-only federated calendars."""

import hashlib
import json
import xml.etree.ElementTree as ET
from pathlib import Path

from radicale import xmlutils
from radicale.tests import BaseTest

CALENDAR_PATH = "/federation/theatre/"
UID = "shared-call@theatre.example"
STABLE_HREF = hashlib.sha256(UID.encode()).hexdigest() + ".ics"
ITEM_PATH = CALENDAR_PATH + STABLE_HREF

STAGE_EVENT = """\
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Radicale Federation Test//EN
BEGIN:VTIMEZONE
TZID:Europe/Berlin
BEGIN:STANDARD
DTSTART:19701025T030000
TZOFFSETFROM:+0200
TZOFFSETTO:+0100
RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU
END:STANDARD
END:VTIMEZONE
BEGIN:VEVENT
UID:%s
DTSTAMP:20261201T120000Z
DTSTART;TZID=Europe/Berlin:20261208T190000
DTEND;TZID=Europe/Berlin:20261208T203000
RRULE:FREQ=WEEKLY;COUNT=2
SUMMARY:STAGE CONFIRMED Tuesday
LOCATION:Main stage
END:VEVENT
END:VCALENDAR
""" % UID

REHEARSAL_EVENT = """\
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Radicale Federation Test//EN
BEGIN:VEVENT
UID:%s
DTSTAMP:20261201T120000Z
DTSTART:20261207T180000Z
DTEND:20261207T190000Z
SUMMARY:TEMPORARY REHEARSAL Monday
LOCATION:Rehearsal room
END:VEVENT
END:VCALENDAR
""" % UID


def sync_body(token: str = "") -> str:
    return f"""\
<?xml version="1.0" encoding="utf-8"?>
<D:sync-collection xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
  <D:sync-token>{token}</D:sync-token>
  <D:prop><D:getetag /><C:calendar-data /></D:prop>
</D:sync-collection>
"""


def query_body(start: str, end: str) -> str:
    return f"""\
<?xml version="1.0" encoding="utf-8"?>
<C:calendar-query xmlns:D="DAV:"
                  xmlns:C="urn:ietf:params:xml:ns:caldav">
  <D:prop><D:getetag /><C:calendar-data /></D:prop>
  <C:filter>
    <C:comp-filter name="VCALENDAR">
      <C:comp-filter name="VEVENT">
        <C:time-range start="{start}" end="{end}" />
      </C:comp-filter>
    </C:comp-filter>
  </C:filter>
</C:calendar-query>
"""


def text_of(element: ET.Element, tag: str) -> str:
    child = element.find(".//" + xmlutils.make_clark(tag))
    return child.text or "" if child is not None else ""


class TestFederation(BaseTest):

    def setup_method(self) -> None:
        super().setup_method()
        self.root = Path(self.colpath) / "collection-root"
        self.state_folder = Path(self.colpath) / "federation-state"
        self.rights_file = Path(self.colpath) / "rights"
        self._write_source("teams/stage/stage.ics", STAGE_EVENT,
                           "Stage")
        self._write_source("teams/rehearsal/rehearsal.ics",
                           REHEARSAL_EVENT, "Rehearsal")
        self.calendars = [{
            "id": "theatre",
            "path": "/federation/theatre",
            "displayname": "Theatre Federation",
            "sources": ["/teams/stage", "/teams/rehearsal"],
        }]

    def _write_source(self, relative_file: str, content: str,
                      displayname: str) -> None:
        path = self.root / relative_file
        path.parent.mkdir(parents=True, exist_ok=True)
        props = path.parent / ".Radicale.props"
        props.write_text(json.dumps({
            "tag": "VCALENDAR",
            "D:displayname": displayname,
        }), encoding="utf-8")
        path.write_text(content, encoding="utf-8", newline="")

    def _configure_rights(self, text: str) -> None:
        self.rights_file.write_text(text, encoding="utf-8")
        self.configure({
            "auth": {"type": "none", "delay": "0"},
            "rights": {"type": "from_file",
                       "file": str(self.rights_file)},
            "federation": {
                "calendars": json.dumps(self.calendars),
                "state_folder": str(self.state_folder),
                "sync_token_age": "3600",
            },
        })

    def _initial_rights(self) -> str:
        return """\
[fed-reader]
user: reader
collection: federation/theatre
permissions: r

[fed-other]
user: other
collection: federation/theatre
permissions: r

[stage]
user: reader
collection: teams/stage
permissions: r

[rehearsal]
user: reader
collection: teams/rehearsal
permissions: r
"""

    def _changed_rights(self) -> str:
        return """\
[fed-reader]
user: reader
collection: federation/theatre
permissions: r

[fed-other]
user: other
collection: federation/theatre
permissions: r

[rehearsal-only]
user: reader
collection: teams/rehearsal
permissions: r
"""

    def _sync(self, user: str, token: str = ""):
        status, _, answer = self.request(
            "REPORT", CALENDAR_PATH, sync_body(token), check=207,
            login="%s:" % user)
        return status, ET.fromstring(answer)

    def test_priority_filter_get_and_read_only(self) -> None:
        self._configure_rights(self._initial_rights())

        status, headers, answer = self.request(
            "PROPFIND", CALENDAR_PATH,
            '<?xml version="1.0"?><D:propfind xmlns:D="DAV:" '
            'xmlns:CS="http://calendarserver.org/ns/"><D:prop>'
            "<D:resourcetype /><CS:getctag /><D:getetag /></D:prop>"
            "</D:propfind>",
            check=207, login="reader:", HTTP_DEPTH="1",
            Content_Type="application/xml")
        assert headers["Content-Type"].startswith("text/xml")
        root = ET.fromstring(answer)
        responses = root.findall(xmlutils.make_clark("D:response"))
        hrefs = [
            response.find(xmlutils.make_clark("D:href")).text
            for response in responses
        ]
        assert ITEM_PATH in hrefs
        item_response = next(
            response for response in responses
            if response.find(xmlutils.make_clark("D:href")).text == ITEM_PATH)
        etag = text_of(item_response, "D:getetag")
        assert etag.startswith('"')

        status, _, answer = self.request(
            "GET", ITEM_PATH, check=200, login="reader:")
        assert status == 200
        assert "STAGE CONFIRMED Tuesday" in answer
        assert "RRULE:FREQ=WEEKLY;COUNT=2" in answer
        assert "TZID=Europe/Berlin" in answer
        assert "TEMPORARY REHEARSAL" not in answer

        missing_status, _, _ = self.request(
            "GET", CALENDAR_PATH + "does-not-exist.ics", check=None,
            login="reader:")
        assert missing_status == 404

        # The Monday alternate is masked by the Tuesday winner.
        status, _, monday_answer = self.request(
            "REPORT", CALENDAR_PATH,
            query_body("20261207T000000Z", "20261208T000000Z"),
            check=207, login="reader:")
        monday_root = ET.fromstring(monday_answer)
        assert monday_root.findall(xmlutils.make_clark("D:response")) == []

        status, _, tuesday_answer = self.request(
            "REPORT", CALENDAR_PATH,
            query_body("20261208T000000Z", "20261209T000000Z"),
            check=207, login="reader:")
        tuesday_root = ET.fromstring(tuesday_answer)
        tuesday_response = next(iter(
            tuesday_root.findall(xmlutils.make_clark("D:response"))))
        data = text_of(tuesday_response, "C:calendar-data")
        assert "STAGE CONFIRMED Tuesday" in data
        assert "TEMPORARY REHEARSAL" not in data

        for method, path, kwargs in [
            ("PUT", ITEM_PATH, {"data": STAGE_EVENT}),
            ("DELETE", ITEM_PATH, {}),
            ("MOVE", ITEM_PATH, {
                "HTTP_DESTINATION":
                    "http://127.0.0.1/teams/rehearsal/moved.ics"}),
            ("COPY", ITEM_PATH, {
                "HTTP_DESTINATION":
                    "http://127.0.0.1/teams/rehearsal/copied.ics"}),
        ]:
            status, _, _ = self.request(
                method, path, check=None, login="reader:", **kwargs)
            assert status in (403, 405), (method, status)

        stage_file = self.root / "teams" / "stage" / "stage.ics"
        assert "STAGE CONFIRMED Tuesday" in stage_file.read_text(
            encoding="utf-8")

    def test_permission_takeover_persistent_scoped_sync(self) -> None:
        self._configure_rights(self._initial_rights())
        status, root = self._sync("reader")
        assert status == 207
        token = text_of(root, "D:sync-token")
        assert token.startswith(
            "http://radicale.org/ns/federation-sync/")
        initial_response = next(iter(
            root.findall(xmlutils.make_clark("D:response"))))
        initial_data = text_of(initial_response, "C:calendar-data")
        assert UID in initial_data
        assert "STAGE CONFIRMED Tuesday" in initial_data
        assert "RRULE:FREQ=WEEKLY;COUNT=2" in initial_data

        # Reload rights and create a new Application, as a server restart
        # would.  The token store is persisted in the work directory.
        self._configure_rights(self._changed_rights())

        status, root = self._sync("reader", token)
        assert status == 207
        response = next(iter(root.findall(
            xmlutils.make_clark("D:response"))))
        href = response.find(xmlutils.make_clark("D:href")).text
        assert href == ITEM_PATH
        data = text_of(response, "C:calendar-data")
        assert "TEMPORARY REHEARSAL Monday" in data
        assert "STAGE CONFIRMED Tuesday" not in data

        # The credential is bound to reader and the theatre calendar.
        status, _, answer = self.request(
            "REPORT", CALENDAR_PATH, sync_body(token), check=None,
            login="other:")
        assert status == 403
        error_root = ET.fromstring(answer)
        assert error_root.find(
            ".//" + xmlutils.make_clark("D:valid-sync-token")) is not None

        # Expire the original cursor record and verify the CalDAV error.
        token_name = token.rsplit("/", 1)[-1]
        record_path = (
            self.state_folder / "sync-tokens" / (token_name + ".json"))
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record["expires_at"] = 0
        record_path.write_text(json.dumps(record), encoding="utf-8")
        status, _, answer = self.request(
            "REPORT", CALENDAR_PATH, sync_body(token), check=None,
            login="reader:")
        assert status == 403
        assert "valid-sync-token" in answer
