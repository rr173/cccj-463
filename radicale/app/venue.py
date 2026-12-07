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

"""Authenticated HTTP API for theatre rehearsal-room reservations.

The endpoints live under ``/.venue/``:

* ``POST /.venue/`` (or ``POST /.venue/reservations``) creates a group
  reservation idempotently per account and ``request_id``;
* ``GET  /.venue/`` (or ``GET /.venue/reservations``) lists the caller's
  reservations;
* ``GET  /.venue/reservations/<id>`` reads one reservation;
* ``POST /.venue/reservations/<id>/cancel`` or ``DELETE
  /.venue/reservations/<id>`` cancels it before its first slot starts.

All request and response bodies are JSON.  Helper methods use the
``_venue_`` prefix because Radicale's other optional API mixins define
similar short helper names.
"""

from __future__ import annotations

import json
import socket
from http import client
from typing import Any, Dict, Mapping

from radicale import httputils, types
from radicale.app.base import ApplicationBase
from radicale.venue import VenueError, VenueInvalidRequest

VENUE_PREFIX = "/.venue"
VENUE_ALLOW_HEADER = "GET, HEAD, OPTIONS, POST, DELETE"


class ApplicationPartVenue(ApplicationBase):

    _venue: Any

    def _venue_json_response(self, status: int,
                             payload: Mapping[str, Any]) -> types.WSGIResponse:
        body = json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n"
        headers = {"Content-Type": "application/json; charset=%s" %
                   self._encoding}
        return status, headers, body, None

    def _venue_error_response(self, error: VenueError) -> types.WSGIResponse:
        payload = {"error": {"tag": error.tag, "message": str(error)}}
        return self._venue_json_response(error.status, payload)

    def _venue_read_json_body(
            self, environ: types.WSGIEnviron) -> Dict[str, Any]:
        try:
            content = httputils.read_request_body(self.configuration, environ)
        except RuntimeError as e:
            raise VenueInvalidRequest("Unreadable request body") from e
        except socket.timeout as e:
            raise VenueInvalidRequest("Request timed out") from e
        if not content or not content.strip():
            return {}
        try:
            payload = json.loads(content)
        except json.JSONDecodeError as e:
            raise VenueInvalidRequest("Request body is not valid JSON") from e
        if not isinstance(payload, dict):
            raise VenueInvalidRequest("Request body must be a JSON object")
        return payload

    def handle_venue(self, environ: types.WSGIEnviron, base_prefix: str,
                     path: str, user: str, remote_host: str,
                     remote_useragent: str) -> types.WSGIResponse:
        """Dispatch a request to the venue reservation endpoints."""
        method = environ.get("REQUEST_METHOD", "").upper()
        if method == "OPTIONS":
            headers = {
                "Allow": VENUE_ALLOW_HEADER,
                "DAV": httputils.DAV_HEADERS,
                "Content-Type": "text/plain; charset=%s" % self._encoding,
            }
            return client.OK, headers, None, None
        if not user:
            return httputils.NOT_ALLOWED
        if not self._venue.configured:
            return self._venue_json_response(
                client.CONFLICT,
                {"error": {"tag": "venue-not-configured",
                           "message": "No venue room calendars are configured"}})

        rest = path[len(VENUE_PREFIX):].strip("/")
        segments = [segment for segment in rest.split("/") if segment] if rest \
            else []
        try:
            if not segments:
                if method in ("GET", "HEAD"):
                    return self._venue_list(user)
                if method == "POST":
                    return self._venue_create(user, environ)
                return self._venue_method_not_allowed()

            if segments[0] == "reservations":
                if len(segments) == 1:
                    if method in ("GET", "HEAD"):
                        return self._venue_list(user)
                    if method == "POST":
                        return self._venue_create(user, environ)
                    return self._venue_method_not_allowed()
                if len(segments) == 2:
                    reservation_id = segments[1]
                    if method in ("GET", "HEAD"):
                        return self._venue_view(user, reservation_id)
                    if method == "DELETE":
                        return self._venue_cancel(user, reservation_id, environ)
                    return self._venue_method_not_allowed()
                if len(segments) == 3 and segments[2] == "cancel":
                    if method == "POST":
                        return self._venue_cancel(user, segments[1], environ)
                    return self._venue_method_not_allowed()
                return httputils.NOT_FOUND

            # Short form: /.venue/<reservation-id>[/cancel]
            if len(segments) == 1:
                if method in ("GET", "HEAD"):
                    return self._venue_view(user, segments[0])
                return self._venue_method_not_allowed()
            if len(segments) == 2 and segments[1] == "cancel":
                if method == "POST":
                    return self._venue_cancel(user, segments[0], environ)
                return self._venue_method_not_allowed()
            return httputils.NOT_FOUND
        except VenueError as e:
            return self._venue_error_response(e)

    def _venue_method_not_allowed(self) -> types.WSGIResponse:
        headers = {
            "Allow": VENUE_ALLOW_HEADER,
            "Content-Type": "text/plain; charset=%s" % self._encoding,
        }
        return (client.METHOD_NOT_ALLOWED, headers,
                "The method is not allowed on the venue endpoint.", None)

    def _venue_list(self, user: str) -> types.WSGIResponse:
        with self._storage.acquire_lock("r", user, request="VENUE"):
            reservations = self._venue.list_for(user)
        return self._venue_json_response(client.OK, {"reservations": reservations})

    def _venue_view(self, user: str, reservation_id: str) -> types.WSGIResponse:
        with self._storage.acquire_lock("r", user, request="VENUE"):
            reservation = self._venue.view_for(user, reservation_id)
        return self._venue_json_response(client.OK, {"reservation": reservation})

    def _venue_create(self, user: str,
                      environ: types.WSGIEnviron) -> types.WSGIResponse:
        payload = self._venue_read_json_body(environ)
        request_id = payload.get("request_id", payload.get("request_key"))
        with self._storage.acquire_lock("w", user, request="VENUE"):
            reservation, created = self._venue.create_reservation(
                user, request_id, payload.get("topic"),
                payload.get("slots", payload.get("schedule")),
                payload.get("rooms", payload.get("preferred_rooms",
                                                 payload.get("preferences"))))
        status = client.CREATED if created else client.OK
        return self._venue_json_response(status, {
            "reservation": reservation,
            "replayed": not created,
        })

    def _venue_cancel(self, user: str, reservation_id: str,
                      environ: types.WSGIEnviron) -> types.WSGIResponse:
        # Cancellation is intentionally bodyless; reading an optional JSON
        # body still allows clients to send {} or an idempotency marker.
        if environ.get("CONTENT_LENGTH"):
            self._venue_read_json_body(environ)
        with self._storage.acquire_lock("w", user, request="VENUE"):
            reservation, changed = self._venue.cancel(user, reservation_id)
        return self._venue_json_response(client.OK, {
            "reservation": reservation,
            "changed": changed,
        })
