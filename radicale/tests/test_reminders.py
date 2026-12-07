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

"""Tests for server-side reminder lists."""

import datetime
import json
import os
import xml.etree.ElementTree as ET
from typing import Dict

from zoneinfo import ZoneInfo

from radicale import xmlutils
from radicale.tests import BaseTest

ACCOUNTS = ("alice", "bob")
CALENDAR = "/%s/calendar"
REMINDERS = "/.reminders/"

# All "past" timestamps are far enough in the past to be due; all "future"
# timestamps are far enough in the future to be pending.
PAST_START = "20261101T180000Z"
PAST_TRIGGER = "20261101T174500Z"
FUTURE_START = "20991101T180000Z"


def event_ics(uid: str = "show-1", start: str = PAST_START,
              summary: str = "Rehearsal", extra_event: str = "",
              alarm: str = """\
BEGIN:VALARM\r
ACTION:DISPLAY\r
TRIGGER:-PT15M\r
DESCRIPTION:Reminder\r
END:VALARM\r
""") -> str:
    return """\
BEGIN:VCALENDAR\r
VERSION:2.0\r
PRODID:-//Radicale Reminder Tests//EN\r
BEGIN:VEVENT\r
UID:%s\r
DTSTAMP:20261001T000000Z\r
DTSTART:%s\r
DTEND:20261101T190000Z\r
SUMMARY:%s\r
%s%s\
END:VEVENT\r
END:VCALENDAR\r
""" % (uid, start, summary, extra_event, alarm)


def recurring_ics(uid: str = "show-1", rule: str = "FREQ=DAILY;COUNT=3",
                  start: str = PAST_START, summary: str = "Rehearsal",
                  extra_master: str = "", exceptions: str = "") -> str:
    return """\
BEGIN:VCALENDAR\r
VERSION:2.0\r
PRODID:-//Radicale Reminder Tests//EN\r
BEGIN:VEVENT\r
UID:%s\r
DTSTAMP:20261001T000000Z\r
DTSTART:%s\r
DTEND:20261101T190000Z\r
SUMMARY:%s\r
RRULE:%s\r
%sBEGIN:VALARM\r
ACTION:DISPLAY\r
TRIGGER:-PT15M\r
DESCRIPTION:Reminder\r
END:VALARM\r
END:VEVENT\r
%s\
END:VCALENDAR\r
""" % (uid, start, summary, rule, extra_master, exceptions)


def exception_ics(rid: str, start: str, summary: str = "Rehearsal",
                  status: str = "", alarm: str = "") -> str:
    status_line = "STATUS:%s\r\n" % status if status else ""
    return """\
BEGIN:VEVENT\r
UID:show-1\r
DTSTAMP:20261001T000000Z\r
RECURRENCE-ID:%s\r
DTSTART:%s\r
DTEND:20261101T190000Z\r
SUMMARY:%s\r
%s%s\
END:VEVENT\r
""" % (rid, start, summary, status_line, alarm)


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


class TestReminders(BaseTest):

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
            "reminders": {
                "calendars": json.dumps(
                    {account: (CALENDAR % account).strip("/")
                     for account in ACCOUNTS}),
            },
        })
        for account in ACCOUNTS:
            self.mkcalendar("%s/" % (CALENDAR % account),
                            login="%s:" % account)

    # ------------------------------------------------------------------
    # Helpers

    def _list(self, login: str = "alice", check: int = 200):
        status, _, answer = self.request("GET", REMINDERS, check=check,
                                         login="%s:" % login)
        return json.loads(answer) if answer else {}

    def _ack(self, token: object, login: str = "alice", check: int = 200):
        status, _, answer = self.request(
            "POST", "/.reminders/ack", json.dumps({"token": token}),
            check=check, login="%s:" % login,
            Content_Type="application/json")
        return json.loads(answer) if answer else {}

    def _snooze(self, token: str, until: str, login: str = "alice",
                check: int = 200):
        status, _, answer = self.request(
            "POST", "/.reminders/snooze",
            json.dumps({"token": token, "until": until}),
            check=check, login="%s:" % login,
            Content_Type="application/json")
        return json.loads(answer) if answer else {}

    def _put_event(self, account: str = "alice", name: str = "show.ics",
                   data: str = "", check: int = 201):
        return self.put("%s/%s" % (CALENDAR % account, name), data,
                        check=check, login="%s:" % account)

    def _tokens(self, payload):
        return [entry["token"] for entry in payload["reminders"]]

    def _sync(self, account: str, token: str = ""):
        status, _, answer = self.request(
            "REPORT", "%s/" % (CALENDAR % account), sync_body(token),
            check=207, login="%s:" % account)
        root = ET.fromstring(answer)
        token_text = ""
        token_element = root.find(xmlutils.make_clark("D:sync-token"))
        if token_element is not None and token_element.text:
            token_text = token_element.text.strip()
        changes = {}
        for response in root.findall(xmlutils.make_clark("D:response")):
            href_element = response.find(xmlutils.make_clark("D:href"))
            assert href_element is not None and href_element.text
            href = href_element.text
            propstat = response.find(xmlutils.make_clark("D:propstat"))
            if propstat is None:
                changes[href] = 404
            else:
                changes[href] = 200
        return token_text, changes

    # ------------------------------------------------------------------
    # Listing and supported source events

    def test_single_event_reminder_is_listed_when_due(self) -> None:
        self._put_event(data=event_ics())
        payload = self._list()
        assert len(payload["reminders"]) == 1
        entry = payload["reminders"][0]
        assert entry["summary"] == "Rehearsal"
        assert entry["start"] == PAST_START
        assert entry["trigger_at"] == PAST_TRIGGER
        assert entry["uid"] == "show-1"
        assert entry["recurrence_id"] == PAST_START
        assert entry["token"].startswith("rem1.")
        assert payload["server_time"].endswith("Z")

    def test_future_reminder_is_not_listed(self) -> None:
        self._put_event(data=event_ics(start=FUTURE_START))
        assert self._list()["reminders"] == []

    def test_unsupported_events_produce_no_reminders(self) -> None:
        # No alarm at all.
        self._put_event(name="no-alarm.ics", data=event_ics(
            uid="no-alarm", alarm=""))
        # Two alarms.
        self._put_event(name="two-alarms.ics", data=event_ics(
            uid="two-alarms",
            alarm="""\
BEGIN:VALARM\r
ACTION:DISPLAY\r
TRIGGER:-PT15M\r
END:VALARM\r
BEGIN:VALARM\r
ACTION:DISPLAY\r
TRIGGER:-PT5M\r
END:VALARM\r
"""))
        # Non-DISPLAY alarm.
        self._put_event(name="email-alarm.ics", data=event_ics(
            uid="email-alarm",
            alarm="""\
BEGIN:VALARM\r
ACTION:EMAIL\r
TRIGGER:-PT15M\r
END:VALARM\r
"""))
        # Absolute trigger.
        self._put_event(name="absolute.ics", data=event_ics(
            uid="absolute",
            alarm="""\
BEGIN:VALARM\r
ACTION:DISPLAY\r
TRIGGER;VALUE=DATE-TIME:20261101T174500Z\r
END:VALARM\r
"""))
        # Trigger relative to DTEND.
        self._put_event(name="end-related.ics", data=event_ics(
            uid="end-related",
            alarm="""\
BEGIN:VALARM\r
ACTION:DISPLAY\r
TRIGGER;RELATED=END:-PT15M\r
END:VALARM\r
"""))
        # Non-UTC start.
        self._put_event(name="zoned.ics", data="""\
BEGIN:VCALENDAR\r
VERSION:2.0\r
PRODID:-//Radicale Reminder Tests//EN\r
BEGIN:VEVENT\r
UID:zoned\r
DTSTAMP:20261001T000000Z\r
DTSTART;TZID=Europe/Berlin:20261101T180000\r
DTEND;TZID=Europe/Berlin:20261101T190000\r
SUMMARY:Zoned\r
BEGIN:VALARM\r
ACTION:DISPLAY\r
TRIGGER:-PT15M\r
END:VALARM\r
END:VEVENT\r
END:VCALENDAR\r
""")
        # All of these are ordinary CalDAV resources ...
        for name in ("no-alarm", "two-alarms", "email-alarm", "absolute",
                     "end-related", "zoned"):
            self.get("%s/%s.ics" % (CALENDAR % "alice", name),
                     login="alice:")
        # ... but none of them produces a reminder.
        assert self._list()["reminders"] == []

    def test_recurrence_rule_restrictions(self) -> None:
        # COUNT above the limit.
        self._put_event(name="big.ics", data=recurring_ics(
            uid="big", rule="FREQ=DAILY;COUNT=367"))
        # UNTIL instead of COUNT.
        self._put_event(name="until.ics", data=recurring_ics(
            uid="until", rule="FREQ=DAILY;UNTIL=20261231T000000Z"))
        # Unsupported frequency.
        self._put_event(name="monthly.ics", data=recurring_ics(
            uid="monthly", rule="FREQ=MONTHLY;COUNT=3"))
        # Unsupported rule part.
        self._put_event(name="byday.ics", data=recurring_ics(
            uid="byday", rule="FREQ=WEEKLY;COUNT=3;BYDAY=MO"))
        assert self._list()["reminders"] == []
        # A bounded daily rule at the limit works.  Only the occurrences
        # up to today are due.
        self._put_event(name="ok.ics", data=recurring_ics(
            uid="ok", rule="FREQ=DAILY;COUNT=366"))
        first = datetime.datetime(2026, 11, 1, 18, 0,
                                  tzinfo=ZoneInfo("UTC"))
        days = (datetime.datetime.now(ZoneInfo("UTC")) - first).days + 1
        assert len(self._list()["reminders"]) == min(days, 366)

    def test_daily_and_weekly_expansion(self) -> None:
        self._put_event(name="daily.ics", data=recurring_ics(
            uid="daily", rule="FREQ=DAILY;COUNT=3"))
        self._put_event(name="weekly.ics", data=recurring_ics(
            uid="weekly", rule="FREQ=WEEKLY;COUNT=2;INTERVAL=2",
            start="20261103T180000Z"))
        payload = self._list()
        starts = sorted((entry["uid"], entry["start"])
                        for entry in payload["reminders"])
        assert starts == [
            ("daily", "20261101T180000Z"),
            ("daily", "20261102T180000Z"),
            ("daily", "20261103T180000Z"),
            ("weekly", "20261103T180000Z"),
            ("weekly", "20261117T180000Z"),
        ]
        for entry in payload["reminders"]:
            assert entry["trigger_at"] < entry["start"]

    def test_exdate_removes_occurrence(self) -> None:
        self._put_event(data=recurring_ics(
            extra_master="EXDATE:20261102T180000Z\r\n"))
        starts = [entry["start"] for entry in self._list()["reminders"]]
        assert starts == ["20261101T180000Z", "20261103T180000Z"]

    def test_recurrence_id_reschedule_and_cancel(self) -> None:
        exceptions = (
            exception_ics("20261102T180000Z", "20261102T200000Z",
                          summary="Rehearsal (late)") +
            exception_ics("20261103T180000Z", "20261103T180000Z",
                          status="CANCELLED"))
        self._put_event(data=recurring_ics(exceptions=exceptions))
        entries = self._list()["reminders"]
        assert [(entry["start"], entry["recurrence_id"])
                for entry in entries] == [
            ("20261101T180000Z", "20261101T180000Z"),
            ("20261102T200000Z", "20261102T180000Z"),
        ]
        moved = entries[1]
        assert moved["summary"] == "Rehearsal (late)"
        # The trigger offset is inherited from the master event.
        assert moved["trigger_at"] == "20261102T194500Z"

    def test_exception_with_own_alarm_uses_own_offset(self) -> None:
        exceptions = exception_ics(
            "20261102T180000Z", "20261102T200000Z",
            alarm="""\
BEGIN:VALARM\r
ACTION:DISPLAY\r
TRIGGER;RELATED=START:-PT30M\r
END:VALARM\r
""")
        self._put_event(data=recurring_ics(exceptions=exceptions))
        entries = {entry["recurrence_id"]: entry
                   for entry in self._list()["reminders"]}
        assert entries["20261102T180000Z"]["trigger_at"] == \
            "20261102T193000Z"
        assert entries["20261101T180000Z"]["trigger_at"] == \
            "20261101T174500Z"

    def test_cancelled_master_produces_no_reminders(self) -> None:
        self._put_event(data=recurring_ics(
            extra_master="STATUS:CANCELLED\r\n"))
        assert self._list()["reminders"] == []

    def test_range_exception_is_not_supported(self) -> None:
        exceptions = """\
BEGIN:VEVENT\r
UID:show-1\r
DTSTAMP:20261001T000000Z\r
RECURRENCE-ID;RANGE=THISANDFUTURE:20261102T180000Z\r
DTSTART:20261102T200000Z\r
DTEND:20261102T210000Z\r
SUMMARY:Rehearsal\r
END:VEVENT\r
"""
        self._put_event(data=recurring_ics(exceptions=exceptions))
        assert self._list()["reminders"] == []

    # ------------------------------------------------------------------
    # Acknowledge and snooze

    def test_acknowledge_hides_reminder_and_is_idempotent(self) -> None:
        self._put_event(data=event_ics())
        token = self._tokens(self._list())[0]
        first = self._ack(token)
        assert first["changed"] is True
        assert first["reminder"]["state"] == "acknowledged"
        assert self._list()["reminders"] == []
        # A repeated acknowledgement of the same operation is safe.
        second = self._ack(token)
        assert second["changed"] is False
        assert second["reminder"]["state"] == "acknowledged"

    def test_two_devices_share_one_processing_state(self) -> None:
        self._put_event(data=event_ics())
        # Both devices fetch the list and receive the same token.
        token_phone = self._tokens(self._list())[0]
        token_desktop = self._tokens(self._list())[0]
        assert token_phone == token_desktop
        # The phone acknowledges.
        assert self._ack(token_phone)["changed"] is True
        # The desktop's repeated acknowledgement is a safe no-op ...
        assert self._ack(token_desktop)["changed"] is False
        # ... but a stale snooze is rejected as a conflict.
        conflict = self._snooze(token_desktop, "20991201T000000Z", check=409)
        assert conflict["error"]["tag"] == "reminder-conflict"

    def test_snooze_hides_and_reappears(self) -> None:
        self._put_event(data=event_ics())
        token = self._tokens(self._list())[0]
        response = self._snooze(token, "20991201T000000Z")
        assert response["reminder"]["state"] == "snoozed"
        assert response["reminder"]["snooze_until"] == "20991201T000000Z"
        assert self._list()["reminders"] == []
        # Once the snooze expires the reminder is due again.  (The manager
        # is called with a simulated clock to avoid sleeping.)
        manager = self.application._reminders
        later = datetime.datetime(2099, 12, 2, tzinfo=ZoneInfo("UTC"))
        with self.application._storage.acquire_lock(
                "w", "alice", request="TEST"):
            payload = manager.list_due("alice", later)
        assert len(payload["reminders"]) == 1
        assert payload["reminders"][0]["start"] == PAST_START
        # The reappearing reminder carries a fresh token; the pre-snooze
        # token is stale.
        stale = self._ack(token, check=409)
        assert stale["error"]["tag"] == "reminder-conflict"
        self._ack(payload["reminders"][0]["token"])
        assert self._list()["reminders"] == []

    def test_snooze_requires_future_utc_until(self) -> None:
        self._put_event(data=event_ics())
        token = self._tokens(self._list())[0]
        for until in ("20200101T000000Z", "2026-12-01T00:00:00Z",
                      "20261201T000000", "tomorrow"):
            response = self._snooze(token, until, check=400)
            assert response["error"]["tag"] == "reminder-invalid-request"

    def test_operations_do_not_touch_calendar_content(self) -> None:
        self._put_event(data=event_ics())
        _, before = self.get("%s/show.ics" % (CALENDAR % "alice"),
                             login="alice:")
        token, changes = self._sync("alice")
        reminder_token = self._tokens(self._list())[0]
        self._ack(reminder_token)
        _, after = self.get("%s/show.ics" % (CALENDAR % "alice"),
                            login="alice:")
        assert before == after
        # CalDAV sync sees no change at all.
        _, changes = self._sync("alice", token)
        assert changes == {}

    def test_acknowledge_only_affects_one_occurrence(self) -> None:
        self._put_event(data=recurring_ics())
        entries = self._list()["reminders"]
        assert len(entries) == 3
        self._ack(entries[0]["token"])
        remaining = self._list()["reminders"]
        assert [entry["start"] for entry in remaining] == [
            "20261102T180000Z", "20261103T180000Z"]

    # ------------------------------------------------------------------
    # Lifecycle rules

    def test_summary_change_keeps_processing_state(self) -> None:
        self._put_event(data=event_ics())
        token = self._tokens(self._list())[0]
        self._ack(token)
        self._put_event(data=event_ics(summary="Dress rehearsal"), check=204)
        # Still acknowledged; nothing reappears.
        assert self._list()["reminders"] == []
        # A second, still pending event shows the new summary.
        self._put_event(name="other.ics", data=event_ics(
            uid="show-2", summary="Dress rehearsal"))
        entries = self._list()["reminders"]
        assert [entry["summary"] for entry in entries] == ["Dress rehearsal"]

    def test_time_change_restarts_lifecycle(self) -> None:
        self._put_event(data=event_ics())
        token = self._tokens(self._list())[0]
        self._ack(token)
        assert self._list()["reminders"] == []
        # Move the event: the old acknowledgement must not carry over.
        self._put_event(data=event_ics(start="20261102T190000Z"),
                        check=204)
        entries = self._list()["reminders"]
        assert len(entries) == 1
        assert entries[0]["start"] == "20261102T190000Z"
        assert entries[0]["trigger_at"] == "20261102T184500Z"
        # The old token cannot acknowledge the new lifecycle.
        stale = self._ack(token, check=409)
        assert stale["error"]["tag"] == "reminder-stale"
        self._ack(entries[0]["token"])
        assert self._list()["reminders"] == []

    def test_trigger_change_restarts_lifecycle(self) -> None:
        self._put_event(data=event_ics())
        token = self._tokens(self._list())[0]
        self._snooze(token, "20991201T000000Z")
        # Change the alarm offset: the snooze is void.
        self._put_event(data=event_ics(alarm="""\
BEGIN:VALARM\r
ACTION:DISPLAY\r
TRIGGER:-PT30M\r
END:VALARM\r
"""), check=204)
        entries = self._list()["reminders"]
        assert len(entries) == 1
        assert entries[0]["trigger_at"] == "20261101T173000Z"
        assert self._ack(token, check=409)["error"]["tag"] == "reminder-stale"

    def test_reschedule_of_other_occurrence_keeps_state(self) -> None:
        exceptions = exception_ics("20261103T180000Z", "20261103T200000Z")
        self._put_event(data=recurring_ics())
        entries = self._list()["reminders"]
        first_token = entries[0]["token"]
        self._ack(first_token)
        # Reschedule the third occurrence only.
        self._put_event(data=recurring_ics(exceptions=exceptions), check=204)
        entries = self._list()["reminders"]
        # The first occurrence stays acknowledged, the second is untouched,
        # the third restarts at its new time.
        assert [(entry["start"], entry["recurrence_id"])
                for entry in entries] == [
            ("20261102T180000Z", "20261102T180000Z"),
            ("20261103T200000Z", "20261103T180000Z"),
        ]
        # The acknowledgement of the first occurrence survived.
        assert self._ack(first_token)["changed"] is False

    def test_cancelled_occurrence_ends_lifecycle(self) -> None:
        self._put_event(data=recurring_ics())
        entries = self._list()["reminders"]
        cancelled_token = entries[1]["token"]
        self._ack(cancelled_token)
        exceptions = exception_ics("20261102T180000Z", "20261102T180000Z",
                                   status="CANCELLED")
        self._put_event(data=recurring_ics(exceptions=exceptions), check=204)
        starts = [entry["start"] for entry in self._list()["reminders"]]
        assert starts == ["20261101T180000Z", "20261103T180000Z"]
        # The cancelled occurrence's token is dead.
        assert self._ack(cancelled_token, check=409)["error"]["tag"] == \
            "reminder-stale"
        # Restoring the occurrence starts a new, unacknowledged lifecycle
        # for it; the other occurrences keep their state.
        self._put_event(data=recurring_ics(), check=204)
        entries = self._list()["reminders"]
        assert [entry["start"] for entry in entries] == [
            "20261101T180000Z", "20261102T180000Z", "20261103T180000Z"]
        restored = entries[1]
        assert restored["token"] != cancelled_token
        assert self._ack(cancelled_token, check=409)["error"]["tag"] == \
            "reminder-stale"

    def test_delete_and_restore_event_starts_new_lifecycle(self) -> None:
        self._put_event(data=event_ics())
        token = self._tokens(self._list())[0]
        self._ack(token)
        assert self._list()["reminders"] == []
        self.request("DELETE", "%s/show.ics" % (CALENDAR % "alice"),
                     check=200, login="alice:")
        assert self._list()["reminders"] == []
        # Restoring the identical event produces a fresh reminder.
        self._put_event(data=event_ics())
        entries = self._list()["reminders"]
        assert len(entries) == 1
        assert entries[0]["token"] != token
        assert self._ack(token, check=409)["error"]["tag"] == \
            "reminder-stale"

    def test_removed_alarm_ends_lifecycle(self) -> None:
        self._put_event(data=event_ics())
        token = self._tokens(self._list())[0]
        self._put_event(data=event_ics(alarm=""), check=204)
        assert self._list()["reminders"] == []
        assert self._ack(token, check=409)["error"]["tag"] == \
            "reminder-stale"
        # Re-adding the alarm restarts the lifecycle.
        self._put_event(data=event_ics(), check=204)
        assert len(self._list()["reminders"]) == 1

    def test_move_keeps_processing_state(self) -> None:
        self._put_event(data=event_ics())
        token = self._tokens(self._list())[0]
        self._snooze(token, "20991201T000000Z")
        self.request(
            "MOVE", "%s/show.ics" % (CALENDAR % "alice"), check=201,
            login="alice:",
            HTTP_DESTINATION="http://127.0.0.1/alice/calendar/renamed.ics")
        # The rename does not disturb the snoozed lifecycle.
        assert self._list()["reminders"] == []
        # Unsnooze by simulating expiry, then acknowledge with the token
        # issued after the move.
        manager = self.application._reminders
        later = datetime.datetime(2099, 12, 2, tzinfo=ZoneInfo("UTC"))
        with self.application._storage.acquire_lock(
                "w", "alice", request="TEST"):
            payload = manager.list_due("alice", later)
        self._ack(payload["reminders"][0]["token"])
        assert self._list()["reminders"] == []

    def test_move_between_calendars(self) -> None:
        self._put_event(data=event_ics())
        token = self._tokens(self._list())[0]
        self._ack(token)
        self.mkcalendar("/alice/other/", login="alice:")
        # Moving the event out of the reminder calendar ends the
        # lifecycle; the acknowledgement stays with the old lifecycle.
        self.request(
            "MOVE", "%s/show.ics" % (CALENDAR % "alice"), check=201,
            login="alice:",
            HTTP_DESTINATION="http://127.0.0.1/alice/other/show.ics")
        assert self._list()["reminders"] == []
        assert self._ack(token, check=409)["error"]["tag"] == \
            "reminder-stale"
        # Moving it back starts a fresh, unacknowledged lifecycle.
        self.request(
            "MOVE", "/alice/other/show.ics", check=201, login="alice:",
            HTTP_DESTINATION="http://127.0.0.1/alice/calendar/show.ics")
        entries = self._list()["reminders"]
        assert len(entries) == 1
        assert entries[0]["token"] != token

    def test_collection_delete_and_replace(self) -> None:
        self._put_event(data=event_ics())
        token = self._tokens(self._list())[0]
        self._ack(token)
        # Replacing the whole collection with the same content keeps the
        # processing state (the occurrence is unchanged).
        self.put("%s/" % (CALENDAR % "alice"), event_ics(), check=201,
                 login="alice:")
        assert self._list()["reminders"] == []
        # Deleting the whole collection ends every lifecycle.
        self.request("DELETE", "%s/" % (CALENDAR % "alice"), check=200,
                     login="alice:")
        assert self._list()["reminders"] == []
        self.mkcalendar("%s/" % (CALENDAR % "alice"), login="alice:")
        self._put_event(data=event_ics())
        entries = self._list()["reminders"]
        assert len(entries) == 1
        assert self._ack(token, check=409)["error"]["tag"] == \
            "reminder-stale"

    def test_ancestor_collection_delete_ends_lifecycles(self) -> None:
        self._put_event(data=event_ics())
        token = self._tokens(self._list())[0]
        # Deleting the principal collection removes the reminder calendar
        # with it and ends every lifecycle.
        self.request("DELETE", "/alice/", check=200, login="alice:")
        assert self._list()["reminders"] == []
        assert self._ack(token, check=409)["error"]["tag"] == \
            "reminder-stale"
        # Recreating the calendar starts fresh lifecycles.
        self.mkcalendar("%s/" % (CALENDAR % "alice"), login="alice:")
        self._put_event(data=event_ics())
        entries = self._list()["reminders"]
        assert len(entries) == 1
        assert entries[0]["token"] != token

    def test_ancestor_collection_replace_ends_lifecycles(self) -> None:
        self._put_event(data=event_ics())
        token = self._tokens(self._list())[0]
        self._ack(token)
        # Replacing the principal collection removes the child calendar
        # with it and ends every lifecycle.
        self.put("/alice/", event_ics(), check=201, login="alice:")
        assert self._list()["reminders"] == []
        assert self._ack(token, check=409)["error"]["tag"] == \
            "reminder-stale"

    # ------------------------------------------------------------------
    # Isolation, authentication and endpoint shape

    def test_accounts_are_isolated(self) -> None:
        self._put_event("alice", data=event_ics())
        self._put_event("bob", data=event_ics(uid="bob-show",
                                              summary="Bob's rehearsal"))
        alice_entries = self._list("alice")["reminders"]
        bob_entries = self._list("bob")["reminders"]
        assert [entry["summary"] for entry in alice_entries] == ["Rehearsal"]
        assert [entry["summary"] for entry in bob_entries] == \
            ["Bob's rehearsal"]
        # Bob cannot operate on Alice's reminder.
        assert self._ack(alice_entries[0]["token"], login="bob",
                         check=409)["error"]["tag"] == "reminder-stale"
        self._ack(alice_entries[0]["token"], login="alice")
        assert self._list("alice")["reminders"] == []
        assert len(self._list("bob")["reminders"]) == 1

    def test_unauthenticated_and_unconfigured_accounts(self) -> None:
        status, _, _ = self.request("GET", REMINDERS, check=None)
        assert status == 401
        response = self._list("carol", check=409)
        assert response["error"]["tag"] == "reminder-not-configured"
        status, _, answer = self.request(
            "POST", "/.reminders/ack", "{}", check=None, login="carol:",
            Content_Type="application/json")
        assert status == 409
        assert json.loads(answer)["error"]["tag"] == \
            "reminder-not-configured"

    def test_endpoint_method_and_path_shape(self) -> None:
        status, _, _ = self.request("DELETE", REMINDERS, check=None,
                                    login="alice:")
        assert status == 405
        status, _, _ = self.request("GET", "/.reminders/unknown",
                                    check=None, login="alice:")
        assert status == 404
        status, _, _ = self.request("POST", "/.reminders/unknown", "{}",
                                    check=None, login="alice:",
                                    Content_Type="application/json")
        assert status == 404
        status, headers, _ = self.request("OPTIONS", REMINDERS, check=None)
        assert status == 200 and "POST" in headers.get("Allow", "")

    def test_bad_requests(self) -> None:
        self._put_event(data=event_ics())
        status, _, answer = self.request(
            "POST", "/.reminders/ack", "{not json", check=None,
            login="alice:", Content_Type="application/json")
        assert status == 400
        assert json.loads(answer)["error"]["tag"] == \
            "reminder-invalid-request"
        # Missing token.
        response = self._ack_missing_body()
        assert response["error"]["tag"] == "reminder-invalid-request"
        # Malformed tokens.
        for token in ("", "garbage", "rem1.garbage", 42):
            response = self._ack(token, check=400)
            assert response["error"]["tag"] == "reminder-invalid-request"

    def _ack_missing_body(self):
        status, _, answer = self.request(
            "POST", "/.reminders/ack", "{}", check=400, login="alice:",
            Content_Type="application/json")
        return json.loads(answer)

    # ------------------------------------------------------------------
    # Concurrency

    def test_calendar_change_and_operation_are_linearizable(self) -> None:
        import threading
        self._put_event(data=event_ics())
        token = self._tokens(self._list())[0]
        results: Dict[str, int] = {}

        def reschedule() -> None:
            status, _, _ = self.request(
                "PUT", "%s/show.ics" % (CALENDAR % "alice"),
                event_ics(start="20261102T190000Z"), check=None,
                login="alice:")
            results["put"] = status

        def acknowledge() -> None:
            status, _, _ = self.request(
                "POST", "/.reminders/ack", json.dumps({"token": token}),
                check=None, login="alice:", Content_Type="application/json")
            results["ack"] = status

        threads = [threading.Thread(target=reschedule),
                   threading.Thread(target=acknowledge)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert results["put"] == 204
        # The ack either committed before the reschedule or was rejected
        # as stale after it; both are complete orderings.
        assert results["ack"] in (200, 409)
        # In every ordering the rescheduled occurrence is pending again
        # and the old token stays unusable.
        entries = self._list()["reminders"]
        assert len(entries) == 1
        assert entries[0]["start"] == "20261102T190000Z"
        assert self._ack(token, check=409)["error"]["tag"] == \
            "reminder-stale"

    # ------------------------------------------------------------------
    # Persistence and recovery

    def test_state_survives_restart(self) -> None:
        self._put_event(data=recurring_ics())
        entries = self._list()["reminders"]
        self._ack(entries[0]["token"])
        self._snooze(entries[1]["token"], "20991201T000000Z")
        # Rebuild the application as a restart would.
        self.configure({})
        remaining = self._list()["reminders"]
        assert [entry["start"] for entry in remaining] == \
            ["20261103T180000Z"]

    def test_restart_reconciles_calendar_changes(self) -> None:
        self._put_event(data=event_ics())
        token = self._tokens(self._list())[0]
        self._ack(token)
        # Change the calendar directly on the filesystem, bypassing the
        # reconcile hooks, as an interrupted write could leave it.
        path = os.path.join(self.colpath, "collection-root", "alice",
                            "calendar", "show.ics")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(event_ics(start="20261105T180000Z"))
        # The restart reconciles: the acknowledgement is not applied to
        # the changed reminder.
        self.configure({})
        entries = self._list()["reminders"]
        assert len(entries) == 1
        assert entries[0]["start"] == "20261105T180000Z"
        assert self._ack(token, check=409)["error"]["tag"] == \
            "reminder-stale"

    def test_restart_keeps_unchanged_processing_state(self) -> None:
        self._put_event(data=recurring_ics())
        entries = self._list()["reminders"]
        self._ack(entries[0]["token"])
        # Delete the event file directly and restore it before the
        # restart; the in-between state was never reconciled.
        path = os.path.join(self.colpath, "collection-root", "alice",
                            "calendar", "show.ics")
        with open(path, "r", encoding="utf-8") as handle:
            content = handle.read()
        os.unlink(path)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        self.configure({})
        # The unchanged occurrences kept their processing state.
        remaining = self._list()["reminders"]
        assert [entry["start"] for entry in remaining] == [
            "20261102T180000Z", "20261103T180000Z"]

    def test_interrupted_operation_leaves_consistent_state(self) -> None:
        self._put_event(data=event_ics())
        token = self._tokens(self._list())[0]

        class Crash(Exception):
            pass

        original = self.application._reminders._atomic_write_json

        def crash(*args, **kwargs):
            raise Crash("simulated crash during state write")

        self.application._reminders._atomic_write_json = crash
        try:
            self.request("POST", "/.reminders/ack",
                         json.dumps({"token": token}), check=None,
                         login="alice:", Content_Type="application/json")
        finally:
            self.application._reminders._atomic_write_json = original
        # The failed acknowledgement did not persist; the reminder is
        # still pending after a restart.
        self.configure({})
        entries = self._list()["reminders"]
        assert len(entries) == 1
        self._ack(entries[0]["token"])
        assert self._list()["reminders"] == []

    def test_ordinary_caldav_usage_is_unaffected(self) -> None:
        self._put_event(data=event_ics())
        # PROPFIND/GET/REPORT keep working on the reminder calendar.
        self.propfind("%s/" % (CALENDAR % "alice"), login="alice:")
        self.get("%s/show.ics" % (CALENDAR % "alice"), login="alice:")
        token, changes = self._sync("alice")
        assert changes == {"/alice/calendar/show.ics": 200}
        # A VTODO in the same calendar is fine and produces no reminder.
        self.put("%s/task.ics" % (CALENDAR % "alice"), """\
BEGIN:VCALENDAR\r
VERSION:2.0\r
PRODID:-//Radicale Reminder Tests//EN\r
BEGIN:VTODO\r
UID:task-1\r
DTSTAMP:20261001T000000Z\r
SUMMARY:Build set\r
END:VTODO\r
END:VCALENDAR\r
""", check=201, login="alice:")
        entries = self._list()["reminders"]
        assert [entry["uid"] for entry in entries] == ["show-1"]
