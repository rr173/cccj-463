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

"""Authenticated HTTP endpoints for server-side reminder lists.

The endpoints live under ``/.reminders/``:

* ``GET  /.reminders/`` lists the caller's due, unacknowledged reminders;
* ``POST /.reminders/ack`` acknowledges one reminder occurrence;
* ``POST /.reminders/snooze`` defers one reminder occurrence until a
  future UTC instant.

All endpoints require an authenticated user and only ever expose that
user's own reminder list.  Request and response bodies are JSON.
"""

import json
import socket
from http import client
from typing import Any, Dict, Mapping

from radicale import httputils, types
from radicale.app.base import ApplicationBase
from radicale.reminders import ReminderError, ReminderInvalidRequest, utcnow

REMINDERS_PREFIX = "/.reminders"
REMINDER_ALLOW_HEADER = "GET, HEAD, OPTIONS, POST"


class ApplicationPartReminders(ApplicationBase):

    _reminders: Any

    def _reminder_json_response(self, status: int,
                                payload: Mapping[str, Any]
                                ) -> types.WSGIResponse:
        body = json.dumps(payload, sort_keys=True) + "\n"
        headers = {"Content-Type": "application/json; charset=%s" %
                   self._encoding}
        return status, headers, body, None

    def _reminder_error(self, error: ReminderError) -> types.WSGIResponse:
        payload = {"error": {"tag": error.tag, "message": str(error)}}
        return self._reminder_json_response(error.status, payload)

    def _reminder_read_json_body(self, environ: types.WSGIEnviron
                                 ) -> Dict[str, Any]:
        try:
            content = httputils.read_request_body(self.configuration, environ)
        except RuntimeError as e:
            raise ReminderInvalidRequest("Unreadable request body") from e
        except socket.timeout as e:
            raise ReminderInvalidRequest("Request timed out") from e
        if not content or not content.strip():
            return {}
        try:
            payload = json.loads(content)
        except json.JSONDecodeError as e:
            raise ReminderInvalidRequest("Request body is not valid JSON") \
                from e
        if not isinstance(payload, dict):
            raise ReminderInvalidRequest("Request body must be a JSON object")
        return payload

    @staticmethod
    def _reminder_required(payload: Mapping[str, Any], name: str) -> Any:
        if name not in payload:
            raise ReminderInvalidRequest("Missing %r in request body" % name)
        return payload[name]

    def handle_reminders(self, environ: types.WSGIEnviron, base_prefix: str,
                         path: str, user: str, remote_host: str,
                         remote_useragent: str) -> types.WSGIResponse:
        """Dispatch a request to the reminder endpoints."""
        method = environ.get("REQUEST_METHOD", "").upper()
        if method == "OPTIONS":
            headers = {
                "Allow": REMINDER_ALLOW_HEADER,
                "DAV": httputils.DAV_HEADERS,
                "Content-Type": "text/plain; charset=%s" % self._encoding,
            }
            return client.OK, headers, None, None
        if not user:
            return httputils.NOT_ALLOWED
        rest = path[len(REMINDERS_PREFIX):].strip("/")
        segments = rest.split("/") if rest else []
        if not segments:
            if method in ("GET", "HEAD"):
                return self._reminder_list(user)
            return self._reminder_method_not_allowed()
        if len(segments) == 1 and method == "POST":
            if segments[0] == "ack":
                return self._reminder_ack(user, environ)
            if segments[0] == "snooze":
                return self._reminder_snooze(user, environ)
            return httputils.NOT_FOUND
        return httputils.NOT_FOUND

    def _reminder_method_not_allowed(self) -> types.WSGIResponse:
        headers = {
            "Allow": REMINDER_ALLOW_HEADER,
            "Content-Type": "text/plain; charset=%s" % self._encoding,
        }
        return (client.METHOD_NOT_ALLOWED, headers,
                "The method is not allowed on the reminder endpoint.", None)

    def _reminder_list(self, user: str) -> types.WSGIResponse:
        try:
            with self._storage.acquire_lock("w", user, request="REMINDERS"):
                payload = self._reminders.list_due(user, utcnow())
        except ReminderError as e:
            return self._reminder_error(e)
        return self._reminder_json_response(client.OK, payload)

    def _reminder_ack(self, user: str, environ: types.WSGIEnviron
                      ) -> types.WSGIResponse:
        try:
            self._reminders.require_account(user)
            payload = self._reminder_read_json_body(environ)
            token = self._reminder_required(payload, "token")
            with self._storage.acquire_lock("w", user, request="REMINDERS"):
                view, changed = self._reminders.acknowledge(
                    user, token, utcnow())
        except ReminderError as e:
            return self._reminder_error(e)
        return self._reminder_json_response(
            client.OK, {"reminder": view, "changed": changed})

    def _reminder_snooze(self, user: str, environ: types.WSGIEnviron
                         ) -> types.WSGIResponse:
        try:
            self._reminders.require_account(user)
            payload = self._reminder_read_json_body(environ)
            token = self._reminder_required(payload, "token")
            until = self._reminder_required(payload, "until")
            with self._storage.acquire_lock("w", user, request="REMINDERS"):
                view = self._reminders.snooze(user, token, until, utcnow())
        except ReminderError as e:
            return self._reminder_error(e)
        return self._reminder_json_response(client.OK, {"reminder": view})
