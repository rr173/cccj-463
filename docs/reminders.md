# Server-side reminder lists

Radicale can maintain a **server-side reminder list** for each configured
account.  Stage crew members who maintain their rehearsal schedule from a
phone and a computer share one reminder list: acknowledging or snoozing a
reminder on one device is visible on the other, and the next rehearsal
reminds again as usual.  The feature works with the existing
`multifilesystem` storage backend and does not rely on an external push
service.

The reminder source is ordinary calendar content.  Radicale watches the
configured calendar of each account and derives due reminders from the
`VALARM` definitions inside the events.  Clients poll the reminder list
over an authenticated HTTP endpoint; acknowledging and snoozing are
server-side processing states that never modify the calendar content.

## Supported scope

A `VEVENT` produces reminders when **all** of the following hold:

* it lives in the account's configured reminder calendar;
* its `DTSTART` is a UTC date-time (`YYYYMMDDTHHMMSSZ`);
* it carries **exactly one** `VALARM` with `ACTION:DISPLAY` and a
  duration `TRIGGER` relative to `DTSTART` (the default
  `RELATED=START`, explicit or implied);
* it is either a single event, or it repeats with a single `RRULE` whose
  `FREQ` is `DAILY` or `WEEKLY`, with a `COUNT` of at most 366 and
  optionally `INTERVAL`/`WKST` (no `UNTIL`, no other rule parts, no
  `RDATE`).

Within that model the following recurrence features are supported:

* `EXDATE` exclusions (UTC date-times);
* single `RECURRENCE-ID` exceptions that **reschedule** one occurrence
  (the exception's `DTSTART` becomes the actual start) or **cancel** it
  (`STATUS:CANCELLED`);
* exceptions inherit the master event's alarm offset; an exception that
  carries its own single supported `DISPLAY` alarm uses that offset
  instead.  An exception whose own alarm is not supported produces no
  reminder for that occurrence.

Everything else — events with local or zoned times, multiple or
non-`DISPLAY` alarms, absolute or `RELATED=END` triggers, `RRULE` forms
outside the bounded daily/weekly set, `RDATE`, `VTODO`, `VJOURNAL` —
keeps working through ordinary CalDAV but never appears in the reminder
list.

## Configuration

```ini
[reminders]
calendars = {
  "alice": "alice/calendar",
  "bob": "bob/calendar"
}
state_folder = /var/lib/radicale/reminders
```

* Each key is an account name as produced by the authentication backend.
  An account that is not listed has no reminder list; the endpoint
  answers `409 reminder-not-configured` for it.
* Each value is an existing local `VCALENDAR` collection path in the
  `multifilesystem` storage.  Only this calendar is scanned for
  reminders; other calendars of the account are ignored by the feature.
* Every account needs its own calendar.  A calendar shared by several
  accounts is ignored with a warning, because per-account processing
  states could not be kept separate.
* `state_folder` (optional) stores the persisted processing state.
  Default: `<storage.filesystem_folder>/.Radicale.reminders`.

Access to the reminder endpoint requires an authenticated user, and every
request only ever exposes that user's own list.  Reading the calendar
itself continues to follow the configured `[rights]` rules; the reminder
endpoint adds no new way to read other accounts' data.

## Reminder model

Each occurrence of an event has its own reminder **lifecycle**, identified
by the event `UID` and the *original* occurrence time (the
`RECURRENCE-ID` value; for single events the `DTSTART` value).  A
lifecycle carries:

* the **actual start** and the **trigger time** (start plus alarm
  offset);
* a processing state: `pending`, `acknowledged` or `snoozed` (with a
  snooze target);
* a generation counter that increases with every committed operation.

The lifecycle rules are:

* Renaming the event resource (`MOVE`), changing the summary, or
  changing *other* occurrences does not disturb a lifecycle: the stored
  acknowledgement or snooze is preserved.
* If the actual start or the trigger time of an occurrence changes, its
  old reminder is void: the lifecycle restarts as a fresh,
  unacknowledged reminder at the new trigger time.
* Deleting the event, excluding or cancelling the occurrence, or
  removing the alarm ends the lifecycle.  Restoring the original content
  later starts a **new** lifecycle; earlier acknowledgements are not
  revived.
* Operation tokens are bound to one lifecycle and one generation.  A
  token from an ended or restarted lifecycle is rejected with
  `reminder-stale`; a token whose generation is behind the current
  processing state is rejected with `reminder-conflict`.

These rules hold even when a change and its revert both happen between
two requests of a device, because every calendar write and every reminder
request reconciles the state with the current calendar content.

## HTTP interface

All reminder requests use JSON bodies and live under `/.reminders/`.  All
responses are JSON.  Errors carry a machine-readable tag:

```json
{"error": {"tag": "reminder-conflict", "message": "..."}}
```

| tag | status | meaning |
| --- | --- | --- |
| `reminder-invalid-request` | 400 | malformed body, token or snooze time |
| `reminder-not-configured` | 409 | the account has no reminder calendar |
| `reminder-stale` | 409 | the token's lifecycle ended or restarted |
| `reminder-conflict` | 409 | the token's generation is out of date |

### List due reminders

`GET /.reminders/`

```json
{
  "server_time": "20261207T093000Z",
  "reminders": [
    {
      "token": "rem1.eyJ1Ijoic2hv...",
      "uid": "rehearsal-weekly@stage",
      "recurrence_id": "20261208T180000Z",
      "summary": "Act II rehearsal",
      "start": "20261208T180000Z",
      "trigger_at": "20261208T174500Z"
    }
  ]
}
```

The list contains every occurrence whose trigger time is at or before the
server's current UTC time and that is neither acknowledged nor currently
snoozed — including reminders a device missed while it was offline.
`summary` is the event's current subject, `start` the occurrence's actual
start, `trigger_at` the reminder time and `token` the handle for
operations.  `server_time` lets clients detect clock skew.

### Acknowledge

`POST /.reminders/ack`

```json
{"token": "rem1.eyJ1Ijoic2hv..."}
```

Returns `200` with `{"reminder": {...}, "changed": true}`.  The reminder
disappears from the list on every device of the account.  Repeating the
same acknowledgement (for example a retry, or a second device acting on a
stale list copy) returns `200` with `"changed": false` — it is always
safe.  Acknowledging only affects this one occurrence; later occurrences
of a repeating event remind normally.

### Snooze

`POST /.reminders/snooze`

```json
{"token": "rem1.eyJ1Ijoic2hv...", "until": "20261208T173000Z"}
```

`until` must be a future UTC instant in the form `YYYYMMDDTHHMMSSZ`.
While snoozed, the reminder is hidden from the list; when `until`
passes, it reappears as pending with a fresh token.  Returns `200` with
the updated reminder view.

### Concurrency between devices

Two devices holding the same token race safely: the operation that
matches the current processing state wins.  A repeated acknowledgement of
the already-committed acknowledgement is a safe no-op; any other stale
operation is rejected with `409 reminder-conflict` (or `reminder-stale`
when the lifecycle itself moved on).  All reminder operations and all
calendar writes are serialized by the same storage write lock, so every
outcome corresponds to some complete ordering of the requests.

Acknowledgements and snoozes are pure server-side processing state: they
never rewrite the ICS, produce no CalDAV sync changes, and do not affect
the event's `ETag`.

## Consistency and crash recovery

The processing state is persisted per account as an atomically replaced
JSON file under `state_folder`.  After every calendar `PUT`, `MOVE`,
`DELETE` and whole-collection replacement or deletion, and before every
reminder request, Radicale reconciles the persisted state with the
current calendar content under the storage write lock:

* unchanged occurrences keep their acknowledgement or snooze;
* occurrences with a changed actual start or trigger time restart as
  fresh, unacknowledged lifecycles;
* vanished occurrences end their lifecycle.

If the server exits in the middle of a calendar change and starts again,
the startup reconciliation applies the same rules: an acknowledgement
from an invalidated lifecycle is never applied to a new reminder, and
unchanged reminders never lose their processing state.

## Reproducible HTTP acceptance case

The repository includes a standard-library HTTP acceptance script:

```bash
python3 examples/reminders/run_http_cases.py
```

It starts the real `radicale` server with a `[reminders]` configuration
and demonstrates:

* a recurring rehearsal producing due reminders on two devices of one
  account;
* acknowledging on one device, observing it on the other, a safe repeated
  acknowledgement and a conflicting stale snooze;
* snoozing and reappearance after expiry;
* rescheduling one occurrence of the recurring rehearsal with a
  `RECURRENCE-ID` exception (old token stale, other occurrences
  untouched);
* deleting and restoring the event while a device is offline (restored
  occurrences restart unacknowledged, old tokens stay stale);
* reminder operations leaving the calendar content and CalDAV sync
  untouched.

Use `--workdir` to keep the configuration, calendars, reminder state and
server log:

```bash
python3 examples/reminders/run_http_cases.py \
  --workdir /tmp/radicale-reminders-http-case
```

The script prints `SUCCESS: ... passed, 0 failed` on success.

## Context

This feature is a shared per-account reminder list for local accounts
only.  It does not implement alarm delivery to clients (no push, no
e-mail), per-device alarm state, or scheduling.  Meeting invitations are
a separate feature (see [Meeting invitations](meetings.md)); meeting
copies carry no alarms and never produce reminders.
