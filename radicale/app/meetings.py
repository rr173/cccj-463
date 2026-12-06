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

"""Authenticated HTTP endpoints for server-side meeting invitations.

The endpoints live under ``/.meetings/``:

* ``POST /.meetings/`` creates a meeting (organizer, idempotent);
* ``GET  /.meetings/`` lists the caller's meetings;
* ``GET  /.meetings/<id>`` shows one meeting with the caller's view;
* ``POST /.meetings/<id>/update`` changes time, topic or attendee list;
* ``POST /.meetings/<id>/cancel`` cancels the meeting;
* ``POST /.meetings/<id>/reply`` accepts or declines an invitation.

All endpoints require an authenticated user.  The request body is JSON.
"""

import json
import socket
from http import client
from typing import Any, Dict, Mapping

from radicale import httputils, types
from radicale.app.base import ApplicationBase
from radicale.meetings import MeetingError, MeetingInvalidRequest

MEETINGS_PREFIX = "/.meetings"
MEETING_ALLOW_HEADER = "GET, HEAD, OPTIONS, POST"


class ApplicationPartMeetings(ApplicationBase):

    _meetings: Any

    def _json_response(self, status: int, payload: Mapping[str, Any]
                       ) -> types.WSGIResponse:
        body = json.dumps(payload, sort_keys=True) + "\n"
        headers = {"Content-Type": "application/json; charset=%s" %
                   self._encoding}
        return status, headers, body, None

    def _meeting_error(self, error: MeetingError) -> types.WSGIResponse:
        payload = {"error": {"tag": error.tag, "message": str(error)}}
        return self._json_response(error.status, payload)

    def _read_json_body(self, environ: types.WSGIEnviron
                        ) -> Dict[str, Any]:
        try:
            content = httputils.read_request_body(self.configuration, environ)
        except RuntimeError as e:
            raise MeetingInvalidRequest("Unreadable request body") from e
        except socket.timeout as e:
            raise MeetingInvalidRequest("Request timed out") from e
        if not content or not content.strip():
            return {}
        try:
            payload = json.loads(content)
        except json.JSONDecodeError as e:
            raise MeetingInvalidRequest("Request body is not valid JSON") from e
        if not isinstance(payload, dict):
            raise MeetingInvalidRequest("Request body must be a JSON object")
        return payload

    @staticmethod
    def _required(payload: Mapping[str, Any], name: str) -> Any:
        if name not in payload:
            raise MeetingInvalidRequest("Missing %r in request body" % name)
        return payload[name]

    def handle_meetings(self, environ: types.WSGIEnviron, base_prefix: str,
                        path: str, user: str, remote_host: str,
                        remote_useragent: str) -> types.WSGIResponse:
        """Dispatch a request to the meeting endpoints."""
        method = environ.get("REQUEST_METHOD", "").upper()
        if method == "OPTIONS":
            headers = {
                "Allow": MEETING_ALLOW_HEADER,
                "DAV": httputils.DAV_HEADERS,
                "Content-Type": "text/plain; charset=%s" % self._encoding,
            }
            return client.OK, headers, None, None
        if not user:
            return httputils.NOT_ALLOWED
        if not self._meetings.configured:
            return self._json_response(
                client.CONFLICT,
                {"error": {"tag": "meeting-not-configured",
                           "message": "No meeting calendars are configured"}})

        rest = path[len(MEETINGS_PREFIX):].strip("/")
        segments = rest.split("/") if rest else []
        if not segments:
            if method in ("GET", "HEAD"):
                return self._list(user)
            if method == "POST":
                return self._create(user, environ)
            return self._method_not_allowed()
        if len(segments) == 1:
            meeting_id = segments[0]
            if method in ("GET", "HEAD"):
                return self._view(user, meeting_id)
            return self._method_not_allowed()
        if len(segments) == 2:
            meeting_id, action = segments
            if method != "POST":
                return self._method_not_allowed()
            if action == "reply":
                return self._reply(user, meeting_id, environ)
            if action == "update":
                return self._update(user, meeting_id, environ)
            if action == "cancel":
                return self._cancel(user, meeting_id, environ)
            return httputils.NOT_FOUND
        return httputils.NOT_FOUND

    def _method_not_allowed(self) -> types.WSGIResponse:
        headers = {
            "Allow": MEETING_ALLOW_HEADER,
            "Content-Type": "text/plain; charset=%s" % self._encoding,
        }
        return (client.METHOD_NOT_ALLOWED, headers,
                "The method is not allowed on the meeting endpoint.", None)

    def _list(self, user: str) -> types.WSGIResponse:
        with self._storage.acquire_lock("r", user, request="MEETINGS"):
            payload = self._meetings.list_for(user)
        return self._json_response(client.OK, payload)

    def _view(self, user: str, meeting_id: str) -> types.WSGIResponse:
        try:
            with self._storage.acquire_lock("r", user, request="MEETINGS"):
                view = self._meetings.view_for(user, meeting_id)
        except MeetingError as e:
            return self._meeting_error(e)
        return self._json_response(client.OK, {"meeting": view})

    def _create(self, user: str, environ: types.WSGIEnviron
                ) -> types.WSGIResponse:
        try:
            payload = self._read_json_body(environ)
            with self._storage.acquire_lock("w", user, request="MEETINGS"):
                meeting, created = self._meetings.create(
                    user,
                    self._required(payload, "request_key"),
                    self._required(payload, "summary"),
                    self._required(payload, "start"),
                    self._required(payload, "end"),
                    self._required(payload, "attendees"))
                view = self._meetings.view_for(user, meeting.id)
        except MeetingError as e:
            return self._meeting_error(e)
        status = client.CREATED if created else client.OK
        return self._json_response(status, {"meeting": view,
                                            "replayed": not created})

    def _update(self, user: str, meeting_id: str, environ: types.WSGIEnviron
                ) -> types.WSGIResponse:
        try:
            payload = self._read_json_body(environ)
            with self._storage.acquire_lock("w", user, request="MEETINGS"):
                meeting = self._meetings.update(
                    user, meeting_id,
                    self._required(payload, "version"),
                    self._required(payload, "summary"),
                    self._required(payload, "start"),
                    self._required(payload, "end"),
                    self._required(payload, "attendees"))
                view = self._meetings.view_for(user, meeting.id)
        except MeetingError as e:
            return self._meeting_error(e)
        return self._json_response(client.OK, {"meeting": view})

    def _cancel(self, user: str, meeting_id: str, environ: types.WSGIEnviron
                ) -> types.WSGIResponse:
        try:
            payload = self._read_json_body(environ)
            with self._storage.acquire_lock("w", user, request="MEETINGS"):
                meeting = self._meetings.cancel(
                    user, meeting_id, self._required(payload, "version"))
                view = self._meetings.view_for(user, meeting.id)
        except MeetingError as e:
            return self._meeting_error(e)
        return self._json_response(client.OK, {"meeting": view})

    def _reply(self, user: str, meeting_id: str, environ: types.WSGIEnviron
               ) -> types.WSGIResponse:
        try:
            payload = self._read_json_body(environ)
            with self._storage.acquire_lock("w", user, request="MEETINGS"):
                meeting, changed = self._meetings.reply(
                    user, meeting_id, self._required(payload, "version"),
                    self._required(payload, "partstat"))
                view = self._meetings.view_for(user, meeting.id)
        except MeetingError as e:
            return self._meeting_error(e)
        return self._json_response(client.OK, {"meeting": view,
                                               "changed": changed})
