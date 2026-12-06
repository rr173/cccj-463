# Meeting invitations

Radicale can host **server-side meeting invitations** between local
accounts.  The organizer creates a meeting once through an authenticated
HTTP endpoint; Radicale keeps the authoritative meeting state and writes
ordinary, client-readable `VEVENT` copies into the calendars configured for
the organizer and the invitees.

This is not iCalendar email scheduling.  No invitation e-mail is sent and
clients do not need to process scheduling messages.  Instead:

* every calendar client sees the meeting as a normal `VEVENT`;
* clients receive additions, changes and deletions through the existing
  CalDAV sync (`sync-collection`, `getctag`, `getetag`);
* attendees accept or decline through the meeting endpoint.

The feature works with the existing `multifilesystem` storage backend and
does not add an external service.

## Configuration

```ini
[meetings]
calendars = {
  "alice": "alice/calendar",
  "bob": "bob/calendar",
  "carol": "carol/calendar",
  "dave": "dave/calendar"
}
state_folder = /var/lib/radicale/meetings
```

* Each key is an account name as produced by the authentication backend.
  An account that is not listed cannot organize, join or answer meetings.
* Each value is an existing local `VCALENDAR` collection path in the
  `multifilesystem` storage.  The collection must already exist; Radicale
  never creates calendars implicitly.
* Every account needs its own calendar.  If several accounts are mapped to
  the same calendar, that calendar is ignored with a warning, because
  per-attendee copies could not be kept separate.
* `state_folder` (optional) stores the authoritative meeting records and
  recovery journals.  Default:
  `<storage.filesystem_folder>/.Radicale.meetings`.

Access to the meeting endpoint requires an authenticated user.  The endpoint
itself is not governed by the ordinary collection `[rights]` rules; the
organizer and invited attendees are matched against the configured account
names, and calendar copies are written with the server's own storage access.

## Meeting model

A meeting has:

* an `id` (server-generated, stable for its whole lifetime);
* an `organizer` account;
* a `summary` (topic);
* single UTC `start` and `end` instants in the form `YYYYMMDDTHHMMSSZ`;
* a `version` (starts at `1` and increases with every successful change);
* a `status` of `active` or `cancelled`;
* an attendee list with each account's participation status
  (`NEEDS-ACTION`, `ACCEPTED` or `DECLINED`) and a `removed` flag.

A meeting is identified by a stable resource address:

```text
<calendar>/<meeting-id>.ics
```

The `X-RADICALE-MEETING` marker exists in both the organizer's and the
attendee copies; `X-RADICALE-MEETING-VERSION` carries the meeting version.

The same address is reused for the whole meeting, including after a
reschedule, after an attendee is removed and re-added, and after a client
has seen the resource.  Clients therefore observe reschedules as an in-place
modification and removals as a deletion at the original address.

### Calendar copies

Each meeting produces ordinary `VEVENT` resources carrying
`X-RADICALE-MEETING`, `X-RADICALE-MEETING-ID`, `X-RADICALE-MEETING-VERSION`
and `X-RADICALE-MEETING-ORGANIZER` marker properties.  These resources:

* exist in the organizer's calendar while the meeting is active, and are
  removed on cancellation;
* exist in the calendar of every invitee whose status is `NEEDS-ACTION` or
  `ACCEPTED`;
* do not exist for invitees who have `DECLINED`, have been removed, or
  who are the organizer;
* contain, for an invitee, only that invitee's own `ATTENDEE` entry and
  participation status.  The organizer's copy lists all currently invited
  attendees.

Removing the copy never discards the invitation: an attendee who declined
can still query and change the answer, and the organizer still sees the
answer in the attendee list.

## HTTP interface

All meeting requests use JSON bodies and live under `/.meetings/`.  All
responses are JSON.  Errors carry a machine-readable tag:

```json
{"error": {"tag": "meeting-version-rejected", "message": "..."}}
```

Common error tags:

| tag | meaning |
| --- | --- |
| `meeting-invalid-request` | malformed body, bad timestamp, bad range |
| `meeting-invalid-attendee` | unknown, unsafe or duplicate account |
| `meeting-calendar-unavailable` | configured calendar missing or unusable |
| `meeting-conflict` | request key reused with different content |
| `meeting-version-rejected` | the supplied meeting version is stale |
| `meeting-attendee-removed` | the caller is not a current invitee |
| `meeting-cancelled` | the meeting is cancelled |
| `meeting-not-allowed` | the caller is not the organizer |
| `meeting-not-found` | unknown meeting id or no access to it |

### Create (organizer)

`POST /.meetings/`

```json
{
  "request_key": "invite-2026-12-05-1",
  "summary": "Rehearsal",
  "start": "20261208T180000Z",
  "end": "20261208T190000Z",
  "attendees": ["bob", "carol"]
}
```

Returns `201 Created` with:

```json
{"meeting": { ... }, "replayed": false}
```

`request_key` is an organizer-scoped idempotency key:

* the same key with identical content returns the original meeting id and
  `"replayed": true` with `200 OK`;
* the same key with different content returns `409` and
  `meeting-conflict`.

If any invitee is unknown or any configured calendar is missing or unusable,
the whole request is rejected and nothing is written.

### List and read

* `GET /.meetings/` lists all meetings in which the caller participates
  (as organizer or as a current invitee), including declined and cancelled
  meetings.  Organizer entries carry `attendee_count`; attendee entries carry
  the caller's current `partstat`.
* `GET /.meetings/<id>` returns one meeting:
  * the organizer receives `role: "organizer"` and the complete attendee
    list with each current `partstat` and `removed` flag;
  * an invitee receives `role: "attendee"`, their own participation status
    (including `DECLINED`), and the list of currently invited accounts.

The organizer can always read the meeting, including after cancellation,
and the status is shown as `"cancelled"`.

### Update (organizer)

`POST /.meetings/<id>/update`

```json
{
  "version": 1,
  "summary": "Dress rehearsal",
  "start": "20261209T170000Z",
  "end": "20261209T183000Z",
  "attendees": ["bob", "carol", "dave"]
}
```

Every successful update produces a new meeting version (`version + 1`).
The supplied `version` must equal the current version; otherwise the request
is rejected with `meeting-version-rejected`.

* If the time changes, every still-invited attendee becomes
  `NEEDS-ACTION` again, and every copy is rewritten (declined attendees get
  their copy back because they are pending again).
* If only the topic or attendee list changes, attendance answers of
  continuously invited accounts are preserved.
* Newly added accounts become `NEEDS-ACTION`; removed accounts stop
  receiving a copy.  Re-adding a removed account makes it
  `NEEDS-ACTION` again.

### Cancel (organizer)

`POST /.meetings/<id>/cancel`

```json
{"version": 2}
```

Cancelling creates a new version, marks the meeting `cancelled`, and deletes
every copy.  The meeting record stays readable by the organizer.  Updates,
replies and a second cancellation against a cancelled meeting are refused.

### Reply (attendee)

`POST /.meetings/<id>/reply`

```json
{"version": 2, "partstat": "ACCEPTED"}
```

`partstat` is `ACCEPTED` or `DECLINED`.

* Only the caller's own answer can change.
* A stale `version` is rejected.
* Answers for removed attendees and for cancelled meetings are rejected.
* The caller may change their answer repeatedly at the same meeting version.
* Submitting the same answer again is a no-op:
  `"changed": false`, no new version, no calendar change.

Accepting also creates the attendee's copy if it does not yet exist;
declining removes it.  Declining does not remove the invitation.

## Protection of meeting copies

The copies are owned by the meeting endpoint.  Direct CalDAV requests
cannot bypass the meeting rules:

* `PUT`, `DELETE` and `MOVE` of a meeting copy are refused with
  `403` and a `RADICALE:meeting-managed` error;
* `PUT` of any calendar content containing a Radicale meeting marker is
  refused, whatever the target address;
* overwriting or deleting a calendar collection that holds meeting copies
  is refused;
* `MKCOL`/`MKCALENDAR` cannot create a child below a protected collection.

Ordinary events in the same calendars are unaffected: they can be created,
modified, moved and deleted through CalDAV, and their reads continue to
follow the configured `[rights]`.

## Consistency and crash recovery

Each state change runs under the storage write lock and follows this
sequence:

1. compute the complete target state and the complete set of copy
   operations;
2. write a journal file containing the new meeting record and all copy
   operations;
3. write the new meeting record;
4. apply the copy operations (only changed copies are rewritten);
5. remove the journal.

If the process is interrupted between steps 2 and 5, the journal survives.
On the next start, Radicale replays all journals under the storage write
lock before serving requests, bringing state and copies to the committed
target.  A client therefore sees either the old time everywhere or the new
time everywhere, never a meeting that was rescheduled while its copies still
show the old time.

Requests are serialized by the same storage write lock as ordinary
CalDAV writes.  A reply that races with a reschedule either commits before
the reschedule (and is then reset to `NEEDS-ACTION` by the new version) or
is rejected because its version is stale.  An answer for the old time can
never be stored as an answer for the new version.

## Reproducible HTTP acceptance case

The repository includes a standard-library HTTP acceptance script:

```bash
python3 examples/meetings/run_http_cases.py
```

It creates a temporary Radicale home with four accounts, four calendars,
a rights file allowing each account to use its own calendar, and a
`[meetings]` configuration, then starts the real `radicale` HTTP server.

The script demonstrates:

* an organizer creating a meeting; the organizer and both invitees receiving
  a client-readable `VEVENT`;
* an invitee accepting through the meeting endpoint, and the organizer seeing
  the answer;
* an `OPTIONS`/`GET` client reading the copy;
* a reschedule: every copy changes at the same resource address and every
  invitee becomes pending again;
* an old `sync-collection` credential from a client that has not refreshed
  showing the deleted-and-recreated resource at the same href;
* a stale reply being rejected after the reschedule;
* direct CalDAV writes to a copy being refused.

Use `--workdir` to keep the configuration, calendars, meeting state and
server log:

```bash
python3 examples/meetings/run_http_cases.py \
  --workdir /tmp/radicale-meetings-http-case
```

The script prints `SUCCESS: ... passed, 0 failed` on success.

## Context

This feature is server-side meeting management for local accounts only.  It
does not implement external iTIP/iMIP delivery, per-attendee time zones,
recurring meetings or free/busy negotiation.  Those remain separate
features.
