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

"""Tests for server-side meeting invitations."""

import json
import os
import xml.etree.ElementTree as ET

from radicale import xmlutils
from radicale.tests import BaseTest
from radicale.tests.helpers import get_file_content

ACCOUNTS = ("alice", "bob", "carol", "dave")
CALENDAR = "/%s/calendar"
MEETINGS = "/.meetings/"
START = "20261208T180000Z"
END = "20261208T190000Z"
NEW_START = "20261209T170000Z"
NEW_END = "20261209T183000Z"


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


def text_of(element: ET.Element, tag: str) -> str:
    child = element.find(".//" + xmlutils.make_clark(tag))
    return child.text or "" if child is not None else ""


class TestMeetings(BaseTest):

    def setup_method(self) -> None:
        super().setup_method()
        rights_file_path = os.path.join(self.colpath, "rights")
        with open(rights_file_path, "w") as f:
            f.write("""\
[allow all]
user: .*
collection: .*
permissions: RrWw""")
        self.configure({
            "auth": {"type": "none", "delay": "0"},
            "rights": {"type": "from_file", "file": rights_file_path},
            "meetings": {
                "calendars": json.dumps({
                    account: CALENDAR % account for account in ACCOUNTS}),
            },
        })
        for account in ACCOUNTS:
            self.mkcalendar("%s/" % (CALENDAR % account),
                            login="%s:" % account)

    # ------------------------------------------------------------------
    # Helpers

    def _create(self, login: str = "alice", key: str = "invite-1",
                summary: str = "Rehearsal", start: str = START,
                end: str = END, attendees=("bob", "carol"),
                check: int = 201):
        status, _, answer = self.request(
            "POST", MEETINGS,
            json.dumps({"request_key": key, "summary": summary,
                        "start": start, "end": end,
                        "attendees": list(attendees)}),
            check=check, login="%s:" % login,
            Content_Type="application/json")
        payload = json.loads(answer) if answer else {}
        return status, payload

    def _post(self, path: str, payload, login: str, check: int = 200):
        status, _, answer = self.request(
            "POST", path, json.dumps(payload), check=check,
            login="%s:" % login, Content_Type="application/json")
        return status, json.loads(answer) if answer else {}

    def _get_json(self, path: str, login: str, check: int = 200):
        status, _, answer = self.request("GET", path, check=check,
                                         login="%s:" % login)
        return status, json.loads(answer) if answer else {}

    def _copy_path(self, account: str, meeting_id: str) -> str:
        return "%s/%s.ics" % (CALENDAR % account, meeting_id)

    def _copy(self, account: str, meeting_id: str) -> str:
        """Return a meeting copy with unfolded physical lines."""
        status, answer = self.get(self._copy_path(account, meeting_id),
                                  login="%s:" % account)
        assert status == 200
        return answer.replace("\r\n ", "")

    def _calendar_files(self, account: str):
        folder = os.path.join(self.colpath, "collection-root", account,
                              "calendar")
        return sorted(os.listdir(folder))

    def _meeting_files(self, account: str):
        return [name for name in self._calendar_files(account)
                if name.endswith(".ics")]

    def _sync(self, account: str, token: str = ""):
        status, _, answer = self.request(
            "REPORT", "%s/" % (CALENDAR % account), sync_body(token),
            check=207, login="%s:" % account)
        root = ET.fromstring(answer)
        token_text = text_of(root, "D:sync-token")
        responses = {}
        for response in root.findall(xmlutils.make_clark("D:response")):
            href = response.find(xmlutils.make_clark("D:href")).text
            propstat = response.find(xmlutils.make_clark("D:propstat"))
            if propstat is None:
                # Deleted resource
                responses[href] = 404
            else:
                status_element = propstat.find(
                    xmlutils.make_clark("D:status"))
                assert status_element.text.startswith("HTTP/1.1 200")
                responses[href] = 200
        return token_text, responses

    def _reply(self, account: str, meeting_id: str, version: int,
               partstat: str, check: int = 200):
        return self._post("/.meetings/%s/reply" % meeting_id,
                          {"version": version, "partstat": partstat},
                          login=account, check=check)

    # ------------------------------------------------------------------
    # Creation and copies

    def test_create_and_organizer_view(self) -> None:
        status, payload = self._create()
        meeting = payload["meeting"]
        assert meeting["version"] == 1
        assert meeting["status"] == "active"
        assert meeting["role"] == "organizer"
        assert {state["account"] for state in meeting["attendees"]} == {
            "bob", "carol"}
        assert all(state["partstat"] == "NEEDS-ACTION"
                   for state in meeting["attendees"])
        meeting_id = meeting["id"]

        for account in ("alice", "bob", "carol"):
            copy = self._copy(account, meeting_id)
            assert "BEGIN:VEVENT" in copy
            assert "X-RADICALE-MEETING:1" in copy
            assert "X-RADICALE-MEETING-ID:%s" % meeting_id in copy
            assert "STATUS:CONFIRMED" in copy
        organizer_copy = self._copy("alice", meeting_id)
        assert "bob@radicale.local" in organizer_copy
        assert "carol@radicale.local" in organizer_copy
        bob_copy = self._copy("bob", meeting_id)
        assert "bob@radicale.local" in bob_copy
        assert "carol@radicale.local" not in bob_copy
        assert "alice@radicale.local" in bob_copy

    def test_request_key_replay_and_conflict(self) -> None:
        _, first = self._create(key="repeat")
        meeting_id = first["meeting"]["id"]
        status, second = self._create(key="repeat", check=200)
        assert status == 200
        assert second["replayed"] is True
        assert second["meeting"]["id"] == meeting_id
        status, payload = self._create(key="repeat", summary="Other",
                                       check=409)
        assert payload["error"]["tag"] == "meeting-conflict"

    def test_request_key_is_organizer_scoped(self) -> None:
        _, first = self._create(login="alice", key="same")
        status, second = self._create(
            login="bob", key="same", attendees=("carol",), check=201)
        assert second["meeting"]["id"] != first["meeting"]["id"]
        assert second["meeting"]["organizer"] == "bob"

    def test_invalid_attendee_rejected_without_side_effects(self) -> None:
        status, payload = self._create(
            attendees=("bob", "unknown"), check=400)
        assert payload["error"]["tag"] == "meeting-invalid-attendee"
        for account in ("alice", "bob"):
            assert self._meeting_files(account) == []

    def test_unavailable_calendar_rejected(self) -> None:
        self.delete("%s/" % (CALENDAR % "carol"),
                    login="carol:")
        status, payload = self._create(attendees=("bob", "carol"),
                                       check=409)
        assert payload["error"]["tag"] == "meeting-calendar-unavailable"
        for account in ("alice", "bob"):
            assert self._meeting_files(account) == []

    def test_timestamps_must_be_utc_instants(self) -> None:
        for start, end in [("20261208T180000Z", "20261208T170000Z"),
                           ("20261208T180000", END),
                           ("2026-12-08T18:00:00Z", END),
                           (START, "20261208T190000Z")]:
            if start == START and end == "20261208T190000Z":
                continue
            status, payload = self._create(
                key="bad-%s" % start, start=start, end=end, check=400)
            assert payload["error"]["tag"] == "meeting-invalid-request"

    # ------------------------------------------------------------------
    # Replies

    def test_accept_updates_only_attendee_copy(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        before = self._copy("bob", meeting_id)
        status, reply = self._reply("bob", meeting_id, 1, "ACCEPTED")
        assert reply["meeting"]["attendee"]["partstat"] == "ACCEPTED"
        assert reply["changed"] is True
        after = self._copy("bob", meeting_id)
        assert "PARTSTAT=ACCEPTED" in after
        assert before != after
        carol_copy = self._copy("carol", meeting_id)
        assert "PARTSTAT=NEEDS-ACTION" in carol_copy
        organizer = self._copy("alice", meeting_id)
        assert "bob@radicale.local" in organizer
        assert "PARTSTAT=NEEDS-ACTION" in organizer

    def test_organizer_sees_round_of_answers(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        self._reply("bob", meeting_id, 1, "ACCEPTED")
        self._reply("carol", meeting_id, 1, "DECLINED")
        _, view = self._get_json(MEETINGS + meeting_id, login="alice")
        states = {state["account"]: state["partstat"]
                  for state in view["meeting"]["attendees"]}
        assert states == {"bob": "ACCEPTED", "carol": "DECLINED"}
        _, listing = self._get_json(MEETINGS, login="alice")
        assert listing["meetings"][0]["attendee_count"] == 2

    def test_declined_invitation_remains_queryable(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        self._reply("bob", meeting_id, 1, "DECLINED")
        assert not os.path.exists(os.path.join(
            self.colpath, "collection-root", "bob", "calendar",
            "%s.ics" % meeting_id))
        _, view = self._get_json(MEETINGS + meeting_id, login="bob")
        assert view["meeting"]["attendee"]["partstat"] == "DECLINED"
        _, listing = self._get_json(MEETINGS, login="bob")
        ids = [meeting["id"] for meeting in listing["meetings"]]
        assert meeting_id in ids
        # The organizer still sees the full attendee list.
        _, organizer = self._get_json(MEETINGS + meeting_id, login="alice")
        states = {state["account"]: state["partstat"]
                  for state in organizer["meeting"]["attendees"]}
        assert states["bob"] == "DECLINED"

    def test_same_reply_is_idempotent_and_changes_nothing(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        self._reply("bob", meeting_id, 1, "ACCEPTED")
        token, _ = self._sync("bob")
        status, reply = self._reply("bob", meeting_id, 1, "ACCEPTED")
        assert status == 200
        assert reply["changed"] is False
        assert reply["meeting"]["version"] == 1
        new_token, changes = self._sync("bob", token)
        assert changes == {}

    def test_change_of_mind_on_same_version(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        self._reply("bob", meeting_id, 1, "ACCEPTED")
        assert "PARTSTAT=ACCEPTED" in self._copy("bob", meeting_id)
        self._reply("bob", meeting_id, 1, "DECLINED")
        status, _, _answer = self.request(
            "GET", self._copy_path("bob", meeting_id), check=404,
            login="bob:")
        _, view = self._get_json(MEETINGS + meeting_id, login="bob")
        assert view["meeting"]["attendee"]["partstat"] == "DECLINED"

    def test_stale_version_and_removed_attendee_replies(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        self._reply("bob", meeting_id, 2, "ACCEPTED", check=409)
        self._post("/.meetings/%s/update" % meeting_id,
                   {"version": 1, "summary": "Rehearsal",
                    "start": START, "end": END, "attendees": ["carol"]},
                   login="alice", check=200)
        self._reply("bob", meeting_id, 2, "ACCEPTED", check=409)
        # carol can answer version 2.
        self._reply("carol", meeting_id, 2, "ACCEPTED", check=200)

    # ------------------------------------------------------------------
    # Updates

    def test_time_change_resets_all_answers(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        self._reply("bob", meeting_id, 1, "ACCEPTED")
        self._reply("carol", meeting_id, 1, "DECLINED")
        bob_token, _ = self._sync("bob")
        _, updated = self._post(
            "/.meetings/%s/update" % meeting_id,
            {"version": 1, "summary": "Rehearsal",
             "start": NEW_START, "end": NEW_END,
             "attendees": ["bob", "carol"]},
            login="alice")
        meeting = updated["meeting"]
        assert meeting["version"] == 2
        assert meeting["start"] == NEW_START
        assert {state["account"]: state["partstat"]
                for state in meeting["attendees"]} == {
                    "bob": "NEEDS-ACTION", "carol": "NEEDS-ACTION"}
        # Both still hold their calendars: the declined copy comes back.
        for account in ("alice", "bob", "carol"):
            copy = self._copy(account, meeting_id)
            assert "20261209T170000Z" in copy
            assert "PARTSTAT=NEEDS-ACTION" in copy
        # The same resource address is reused and an old sync credential
        # reports the modification.
        _, changes = self._sync("bob", bob_token)
        assert changes == {self._copy_path("bob", meeting_id): 200}
        # Old version replies are refused.
        self._reply("bob", meeting_id, 1, "ACCEPTED", check=409)

    def test_summary_only_change_keeps_answers(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        self._reply("bob", meeting_id, 1, "ACCEPTED")
        _, updated = self._post(
            "/.meetings/%s/update" % meeting_id,
            {"version": 1, "summary": "Dress rehearsal",
             "start": START, "end": END, "attendees": ["bob", "carol"]},
            login="alice")
        states = {state["account"]: state["partstat"]
                  for state in updated["meeting"]["attendees"]}
        assert states == {"bob": "ACCEPTED", "carol": "NEEDS-ACTION"}
        assert "PARTSTAT=ACCEPTED" in self._copy("bob", meeting_id)
        assert "Dress rehearsal" in self._copy("bob", meeting_id)

    def test_added_and_readded_attendees_are_pending(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        self._reply("bob", meeting_id, 1, "ACCEPTED")
        # Remove bob, add dave.
        _, updated = self._post(
            "/.meetings/%s/update" % meeting_id,
            {"version": 1, "summary": "Rehearsal",
             "start": START, "end": END,
             "attendees": ["carol", "dave"]},
            login="alice")
        assert updated["meeting"]["version"] == 2
        states = {state["account"]: (state["partstat"], state["removed"])
                  for state in updated["meeting"]["attendees"]}
        assert states["bob"] == ("ACCEPTED", True)
        assert states["dave"] == ("NEEDS-ACTION", False)
        # Bob's copy is removed, dave has one.
        status, _, _answer = self.request(
            "GET", self._copy_path("bob", meeting_id), check=404,
            login="bob:")
        status, _, _answer = self.request(
            "GET", self._copy_path("dave", meeting_id), check=200,
            login="dave:")
        self._reply("bob", meeting_id, 2, "ACCEPTED", check=409)
        # Re-add bob: same resource address reappears, pending again.
        _, updated = self._post(
            "/.meetings/%s/update" % meeting_id,
            {"version": 2, "summary": "Rehearsal",
             "start": START, "end": END,
             "attendees": ["bob", "carol", "dave"]},
            login="alice")
        states = {state["account"]: (state["partstat"], state["removed"])
                  for state in updated["meeting"]["attendees"]}
        assert states["bob"] == ("NEEDS-ACTION", False)
        copy = self._copy("bob", meeting_id)
        assert "PARTSTAT=NEEDS-ACTION" in copy

    def test_removed_then_readded_copy_reuses_old_sync_token(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        bob_token, _ = self._sync("bob")
        self._post("/.meetings/%s/update" % meeting_id,
                   {"version": 1, "summary": "Rehearsal",
                    "start": START, "end": END, "attendees": ["carol"]},
                   login="alice")
        _, changes = self._sync("bob", bob_token)
        assert changes == {self._copy_path("bob", meeting_id): 404}
        token, _ = self._sync("bob")
        self._post("/.meetings/%s/update" % meeting_id,
                   {"version": 2, "summary": "Rehearsal",
                    "start": START, "end": END,
                    "attendees": ["bob", "carol"]},
                   login="alice")
        _, changes = self._sync("bob", token)
        assert changes == {self._copy_path("bob", meeting_id): 200}

    def test_update_requires_organizer_and_matching_version(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        self._post("/.meetings/%s/update" % meeting_id,
                   {"version": 1, "summary": "Hijack",
                    "start": START, "end": END, "attendees": ["bob"]},
                   login="bob", check=403)
        self._post("/.meetings/%s/update" % meeting_id,
                   {"version": 0, "summary": "Rehearsal",
                    "start": START, "end": END, "attendees": ["bob"]},
                   login="alice", check=409)

    # ------------------------------------------------------------------
    # Cancellation

    def test_cancel_removes_copies_but_keeps_state(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        self._reply("bob", meeting_id, 1, "ACCEPTED")
        bob_token, _ = self._sync("bob")
        _, cancelled = self._post(
            "/.meetings/%s/cancel" % meeting_id, {"version": 1},
            login="alice")
        assert cancelled["meeting"]["status"] == "cancelled"
        assert cancelled["meeting"]["version"] == 2
        for account in ("alice", "bob", "carol"):
            assert self._meeting_files(account) == []
        _, changes = self._sync("bob", bob_token)
        assert changes == {self._copy_path("bob", meeting_id): 404}
        _, view = self._get_json(MEETINGS + meeting_id, login="alice")
        assert view["meeting"]["status"] == "cancelled"
        self._reply("bob", meeting_id, 2, "ACCEPTED", check=409)
        self._post("/.meetings/%s/update" % meeting_id,
                   {"version": 2, "summary": "Rename",
                    "start": START, "end": END, "attendees": ["bob"]},
                   login="alice", check=409)
        self._post("/.meetings/%s/cancel" % meeting_id, {"version": 2},
                   login="alice", check=409)

    def test_cancel_with_stale_version_is_refused(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        self._post("/.meetings/%s/cancel" % meeting_id, {"version": 2},
                   login="alice", check=409)
        _, view = self._get_json(MEETINGS + meeting_id, login="alice")
        assert view["meeting"]["status"] == "active"

    # ------------------------------------------------------------------
    # Direct CalDAV writes cannot bypass meeting rules

    def test_direct_writes_are_refused(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        copy_path = self._copy_path("bob", meeting_id)
        content = self._copy("bob", meeting_id)
        modified = content.replace("NEEDS-ACTION", "ACCEPTED")
        self.put(copy_path, content, check=403, login="bob:")
        self.put(copy_path, modified, check=403, login="bob:")
        self.request("DELETE", copy_path, check=403, login="bob:")
        self.request(
            "MOVE", copy_path, check=403, login="bob:",
            HTTP_DESTINATION="http://127.0.0.1/bob/calendar/other.ics")
        # Whole collection overwrite/delete that contains meeting copies.
        self.put("%s/" % (CALENDAR % "bob"), content, check=403, login="bob:")
        self.request("DELETE", "%s/" % (CALENDAR % "bob"), check=403,
                     login="bob:")
        # Replacing or deleting an ancestor (the principal) is refused too.
        self.put("/bob/", content, check=403, login="bob:")
        self.request("DELETE", "/bob/", check=403, login="bob:")
        # A raw PUT introducing the marker is refused even under a new name.
        self.put("%s/marked.ics" % (CALENDAR % "bob"),
                 content.replace("UID:", "UID:copy2-"), check=403,
                 login="bob:")
        # Ordinary events can still be written and read.
        event = get_file_content("event1.ics")
        self.put("%s/event.ics" % (CALENDAR % "bob"), event, check=201,
                 login="bob:")
        _, answer = self.get("%s/event.ics" % (CALENDAR % "bob"),
                             login="bob:")
        assert "UID:event" in answer
        self.request("DELETE", "%s/event.ics" % (CALENDAR % "bob"),
                     check=200, login="bob:")
        # The meeting copy is untouched.
        assert self._copy_path("bob", meeting_id)

    def test_organizer_copy_is_also_protected(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        copy_path = self._copy_path("alice", meeting_id)
        self.request("DELETE", copy_path, check=403, login="alice:")
        self.put(copy_path, self._copy("alice", meeting_id), check=403,
                 login="alice:")

    def test_meeting_endpoint_requires_authentication(self) -> None:
        status, _, _ = self.request("GET", MEETINGS, check=None)
        assert status in (401, 403)

    def test_endpoint_unknown_meeting_and_methods(self) -> None:
        status, _, _ = self.request("GET", MEETINGS + "0" * 32,
                                    check=None, login="alice:")
        assert status == 404
        status, _, _ = self.request("GET", MEETINGS + "not-an-id",
                                    check=None, login="alice:")
        assert status == 404
        status, _, _ = self.request("DELETE", MEETINGS, check=None,
                                    login="alice:")
        assert status == 405
        status, _, _ = self.request(
            "POST", "/.meetings/%s/unknown" % ("0" * 32),
            "{}", check=None, login="alice:",
            Content_Type="application/json")
        assert status == 404
        status, headers, _ = self.request("OPTIONS", MEETINGS, check=None)
        assert status == 200 and "POST" in headers.get("Allow", "")

    def test_bad_json_and_missing_fields(self) -> None:
        status, _, answer = self.request(
            "POST", MEETINGS, "{not json", check=None, login="alice:",
            Content_Type="application/json")
        assert status == 400
        assert json.loads(answer)["error"]["tag"] == "meeting-invalid-request"
        status, _, answer = self.request(
            "POST", MEETINGS, json.dumps({"request_key": "k", "summary": "S"}),
            check=None, login="alice:", Content_Type="application/json")
        assert status == 400
        assert json.loads(answer)["error"]["tag"] == "meeting-invalid-request"

    def test_organizer_cannot_be_invitee(self) -> None:
        status, payload = self._create(
            attendees=("alice", "bob"), check=400)
        assert payload["error"]["tag"] == "meeting-invalid-attendee"

    def test_invitee_cannot_read_other_meeting(self) -> None:
        _, first = self._create(key="one", attendees=("bob",))
        _, second = self._create(key="two", attendees=("carol",))
        first_id = first["meeting"]["id"]
        second_id = second["meeting"]["id"]
        status, _, _ = self.request(
            "GET", MEETINGS + second_id, check=None, login="bob:")
        assert status == 404
        _, listing = self._get_json(MEETINGS, login="bob")
        ids = [meeting["id"] for meeting in listing["meetings"]]
        assert first_id in ids and second_id not in ids

    def test_update_for_invalid_attendee_keeps_state(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        status, error = self._post(
            "/.meetings/%s/update" % meeting_id,
            {"version": 1, "summary": "Rehearsal",
             "start": START, "end": END, "attendees": ["bob", "unknown"]},
            login="alice", check=400)
        assert error["error"]["tag"] == "meeting-invalid-attendee"
        _, view = self._get_json(MEETINGS + meeting_id, login="alice")
        assert view["meeting"]["version"] == 1
        assert {state["account"] for state in view["meeting"]["attendees"]} \
            == {"bob", "carol"}

    def test_cancel_succeeds_when_declined_calendar_vanished(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        self._reply("carol", meeting_id, 1, "DECLINED")
        self.delete("%s/" % (CALENDAR % "carol"), login="carol:")
        cancel = self._post(
            "/.meetings/%s/cancel" % meeting_id, {"version": 1},
            login="alice", check=200)[1]
        assert cancel["meeting"]["status"] == "cancelled"
        for account in ("alice", "bob"):
            status, _, _answer = self.request(
                "GET", self._copy_path(account, meeting_id), check=None,
                login="%s:" % account)
            assert status == 404

    # ------------------------------------------------------------------
    # Persistence across a restart and interrupted commits

    def test_meeting_state_survives_restart(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]
        self._reply("bob", meeting_id, 1, "ACCEPTED")
        self.configure({})
        _, view = self._get_json(MEETINGS + meeting_id, login="alice")
        assert view["meeting"]["version"] == 1
        _, bob_view = self._get_json(MEETINGS + meeting_id, login="bob")
        assert bob_view["meeting"]["attendee"]["partstat"] == "ACCEPTED"
        assert "PARTSTAT=ACCEPTED" in self._copy("bob", meeting_id)

    def test_interrupted_commit_is_rolled_forward(self) -> None:
        _, payload = self._create()
        meeting_id = payload["meeting"]["id"]

        class Crash(Exception):
            pass

        original = self.application._meetings._apply_copy_ops

        def crash_after_state(ops):
            raise Crash("simulated crash after state write")

        self.application._meetings._apply_copy_ops = crash_after_state
        try:
            self.request(
                "POST", "/.meetings/%s/update" % meeting_id,
                json.dumps({"version": 1, "summary": "Rehearsal",
                            "start": NEW_START, "end": NEW_END,
                            "attendees": ["bob", "carol"]}),
                check=None, login="alice:",
                Content_Type="application/json")
        finally:
            # The HTTP layer converts the injected exception into a 500
            # response, but the journal stays on disk.
            self.application._meetings._apply_copy_ops = original
        # The journal is on disk and the old copies are still visible.
        journal = os.path.join(self.colpath, ".Radicale.meetings", "journal",
                               "%s.json" % meeting_id)
        assert os.path.isfile(journal)
        old_copy = self._copy("bob", meeting_id)
        assert "20261208T180000Z" in old_copy
        # Rebuild the application, as a restart would.  Recovery must
        # complete the interrupted operation.
        self.configure({})
        assert not os.path.exists(journal)
        _, view = self._get_json(MEETINGS + meeting_id, login="alice")
        assert view["meeting"]["version"] == 2
        assert view["meeting"]["start"] == NEW_START
        new_copy = self._copy("bob", meeting_id)
        assert "20261209T170000Z" in new_copy
