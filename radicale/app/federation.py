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

"""WSGI protocol adapter for read-only federated calendars."""

import socket
from http import client
from urllib.parse import quote

from radicale import httputils, types, xmlutils
from radicale.app.base import Access, ApplicationBase
from radicale.app.propfind import xml_propfind
from radicale.app.report import free_busy_report, xml_report
from radicale.federation import FederatedCollection, FederationManager
from radicale.log import logger

FEDERATION_READ_METHODS = ("GET", "HEAD", "OPTIONS", "PROPFIND", "REPORT")
FEDERATION_ALLOW_HEADER = ", ".join(FEDERATION_READ_METHODS)


class ApplicationPartFederation(ApplicationBase):
    """Handle requests whose sanitized path matches a federated calendar."""

    _federation: FederationManager

    def _federation_error(self, status: int, message: str) -> types.WSGIResponse:
        headers = {
            "Content-Type": "text/plain; charset=%s" % self._encoding,
            "Allow": FEDERATION_ALLOW_HEADER,
            "DAV": httputils.DAV_HEADERS,
        }
        return status, headers, message, None

    def _federation_target(self, path: str, calendar, collection: FederatedCollection):
        """Return ``(item_name, item)`` for a federated item request."""
        request_key = path.strip("/")
        if request_key == calendar.key:
            return "", None
        prefix = calendar.key + "/"
        if not request_key.startswith(prefix):
            return None, None
        item_name = request_key[len(prefix):]
        if not item_name or "/" in item_name or item_name in (".", ".."):
            return None, None
        entry = collection._view.entries.get(item_name)
        if entry is None:
            return item_name, None
        return item_name, collection._make_item(entry)

    def handle_federation(self, environ: types.WSGIEnviron,
                          base_prefix: str, path: str, user: str,
                          remote_host: str,
                          remote_useragent: str) -> types.WSGIResponse:
        """Dispatch a request to a configured federated calendar."""
        calendar = self._federation.match(path)
        if calendar is None:
            return httputils.NOT_FOUND

        method = environ.get("REQUEST_METHOD", "").upper()
        if method == "OPTIONS":
            headers = {
                "Allow": FEDERATION_ALLOW_HEADER,
                "DAV": httputils.DAV_HEADERS,
                "Content-Type": "text/plain; charset=%s" % self._encoding,
            }
            return client.OK, headers, None, None

        # The federated address is itself governed by the existing rights
        # backend.  Source readability is checked while building the view.
        access = Access(self._rights, user, path)
        if not access.check("r"):
            logger.info("Access to federated calendar %r denied for %s",
                        path, repr(user) if user else "anonymous user")
            return httputils.NOT_ALLOWED

        if method not in FEDERATION_READ_METHODS:
            logger.warning(
                "Refusing %s through read-only federated address %r for %s",
                method, path, repr(user) if user else "anonymous user")
            return self._federation_error(
                client.FORBIDDEN,
                "Federated calendars are read-only; %s is not allowed." %
                method)

        xml_request = None
        if method in ("PROPFIND", "REPORT"):
            try:
                xml_request = self._read_xml_request_body(environ)
            except RuntimeError as e:
                logger.warning("Bad XML request on federated path %r: %s",
                               path, e, exc_info=True)
                return httputils.BAD_REQUEST
            except socket.timeout:
                logger.debug("Client timed out on federated path %r", path)
                return httputils.REQUEST_TIMEOUT

        # One shared read lock covers discovery and enumeration of every
        # source used by this complete snapshot.
        with self._storage.acquire_lock("r", user):
            view = self._federation.build_view(calendar, user)
        collection = FederatedCollection(
            self._federation, calendar, user, view)

        item_name, item = self._federation_target(path, calendar, collection)
        if item_name is None or (item_name and item is None):
            return httputils.NOT_FOUND
        if item is not None:
            item_access = Access(self._rights, user, path)
            if not item_access.check("r", item):
                return httputils.NOT_ALLOWED

        if method in ("GET", "HEAD"):
            if item is not None:
                content_type = xmlutils.OBJECT_MIMETYPES[item.name]
                headers = {
                    "Content-Type": "%s; charset=%s" % (
                        content_type, self._encoding),
                    "ETag": item.etag,
                    "Last-Modified": item.last_modified or "",
                }
                answer = item.serialize()
            else:
                filename = "%s.ics" % calendar.id
                encoded_filename = quote(filename, encoding=self._encoding)
                headers = {
                    "Content-Type": (
                        "text/calendar; charset=%s" % self._encoding),
                    "ETag": collection.etag,
                    "Last-Modified": collection.last_modified,
                    "Content-Disposition":
                        "attachment; filename*=%s''%s" %
                        (self._encoding, encoded_filename),
                }
                answer = collection.serialize()
            return client.OK, headers, answer, None

        if method == "PROPFIND":
            headers = {
                "DAV": httputils.DAV_HEADERS,
                "Content-Type": "text/xml; charset=%s" % self._encoding,
            }
            if item is not None:
                allowed_items = [(item, "r")]
            else:
                depth = environ.get("HTTP_DEPTH", "0")
                allowed_items = [(collection, "r")]
                if depth != "0":
                    allowed_items.extend(
                        (virtual_item, "r")
                        for virtual_item in collection.get_all())
            try:
                xml_answer = xml_propfind(
                    base_prefix, path, xml_request, allowed_items, user,
                    self._encoding, max_resource_size=self._max_resource_size)
            except Exception as e:
                logger.warning("Federated PROPFIND failed on %r: %s", path,
                               e, exc_info=True)
                return httputils.INTERNAL_SERVER_ERROR
            if xml_answer is None:
                return httputils.NOT_ALLOWED
            return (client.MULTI_STATUS, headers,
                    self._xml_response(xml_answer),
                    xmlutils.pretty_xml(xml_request))

        # REPORT: calendar-query, calendar-multiget and sync-collection all
        # operate on the same winning view.
        headers = {
            "Content-Type": "text/xml; charset=%s" % self._encoding,
        }
        max_occurrence = self.configuration.get(
            "reporting", "max_freebusy_occurrence")
        try:
            if xml_request is not None and xml_request.tag == \
                    xmlutils.make_clark("C:free-busy-query"):
                status, answer = free_busy_report(
                    base_prefix, path, xml_request, collection,
                    self._encoding, lambda: None, max_occurrence)
                headers["Content-Type"] = "text/calendar; charset=%s" % \
                                          self._encoding
                return (status, headers, str(answer),
                        xmlutils.pretty_xml(xml_request))

            status, xml_answer = xml_report(
                base_prefix, path, xml_request, collection, self._encoding,
                lambda: None, max_occurrence, user, remote_host,
                remote_useragent)
        except ValueError as e:
            logger.warning("Bad federated REPORT request on %r: %s", path,
                           e, exc_info=True)
            return httputils.BAD_REQUEST
        except Exception as e:
            logger.error("Federated REPORT failed on %r: %s", path, e,
                         exc_info=True)
            return httputils.INTERNAL_SERVER_ERROR
        return (status, headers, self._xml_response(xml_answer),
                xmlutils.pretty_xml(xml_request))
