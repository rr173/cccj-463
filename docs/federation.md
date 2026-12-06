# Read-only federated calendars

Radicale can expose a **virtual, read-only CalDAV calendar** that merges
several existing local `multifilesystem` calendars.  The source calendars
continue to be edited by their original teams through their normal Radicale
addresses.

A federated calendar has:

* an independent URL path configured in `[federation]`;
* an ordered list of local Radicale collection paths used as sources;
* the same authentication and `[rights]` rules as ordinary collections;
* one stable federated resource address per iCalendar `UID`;
* CalDAV `PROPFIND`, `REPORT` (`calendar-query`, `calendar-multiget` and
  `sync-collection`), `GET` and `HEAD` support;
* no write, delete, move or copy operation through the federated address.

The feature works with the existing `multifilesystem` storage backend.  It
does not copy or rewrite source calendars and does not add an external
service or frontend.

## Configuration

Add a `[federation]` section to the Radicale configuration file.  The
`calendars` option is a JSON list.  Source paths are Radicale collection
paths (the logical paths used by the storage and rights backend), ordered
from highest priority to lowest priority.

```ini
[federation]

# JSON list of federated calendars.
calendars = [
  {
    "id": "theatre",
    "path": "/federation/theatre",
    "displayname": "Theatre Combined Rehearsal Calendar",
    "sources": [
      "/teams/stage",
      "/teams/rehearsal",
      "/teams/lighting"
    ]
  }
]

# Persisted per-user sync credentials live under this directory.
# Default: <storage.filesystem_folder>/.Radicale.federation
state_folder = /var/lib/radicale/federation

# Maximum age of a federation sync credential, in seconds.
# Default: 2592000 (30 days)
sync_token_age = 2592000
```

In this example the subscription URL for a CalDAV client is:

```text
https://radicale.example/radicale/federation/theatre/
```

Use the real host, port and optional reverse-proxy prefix.  The trailing
slash is the canonical collection address; requests with or without the
trailing slash are routed to the same federated calendar.

The optional `id` is the stable identity used for persisted sync
credentials.  If omitted, it is derived from `path`.  Keep `id` and `path`
stable when changing source order or the source list; this allows clients
to keep using an unexpired sync credential after a restart or configuration
change.

## Rights

Both the federated address and every source collection are checked with the
currently logged-in user and the configured rights backend.

For `[rights] type = from_file`, the example above needs at least:

```ini
[federation-readers]
user: reader1|reader2
collection: federation/theatre
permissions: r

[stage-team]
user: stage-team
collection: teams/stage
permissions: rw

[rehearsal-team]
user: rehearsal-team
collection: teams/rehearsal
permissions: rw

[lighting-team]
user: lighting-team
collection: teams/lighting
permissions: rw

[stage-readers]
user: reader1|reader2
collection: teams/stage
permissions: r

[rehearsal-readers]
user: reader1|reader2
collection: teams/rehearsal
permissions: r

[lighting-readers]
user: reader1|reader2
collection: teams/lighting
permissions: r
```

The first matching rights rule is used, as usual.  A reader only sees a
source when that user has calendar read permission (`r`) on the source
collection.  A source that is missing, is not a `VCALENDAR`, cannot be
enumerated, or contains no readable `VEVENT` is skipped.

For anonymous read-only access, use a user pattern such as `user: .*` and
authenticate according to the deployment.  The federated path and each
source path still have to match a granting rule.

## Merge and addressing rules

For each request and user, Radicale builds one complete snapshot:

1. Visit configured sources in priority order.
2. Check the current user's read rights for that source.
3. Enumerate the source's `VEVENT` resources.
4. Index resources by their iCalendar `UID`.
5. For a UID not already won by a higher-priority readable source, select
   that resource in full.

The delivered resource is the winning source item itself.  Its `RRULE`,
`RDATE`, `EXDATE`, recurrence overrides, `VTIMEZONE` and all other
properties are preserved.

The federated address for a UID is deterministic:

```text
/federation/<calendar-path>/<sha256(UID)>.ics
```

Therefore the same UID always has the same federated URL when:

* the winning source file is renamed;
* a lower- or higher-priority source takes over;
* the UID temporarily disappears and later reappears;
* Radicale restarts;
* source order or the source list changes without changing the effective
  winner.

If the winning resource changes because a higher-priority source is deleted,
loses read permission, or is removed from the configuration, the first
remaining readable candidate immediately becomes the winner.  The federated
URL does not change.  Date queries, member enumeration, `GET`/`HEAD`,
`calendar-multiget` and sync all use the same winning snapshot.  For
example, if the winner is on Tuesday and a masked candidate is on Monday,
a query restricted to Monday does not return that UID.

If identical content is supplied by another source that takes over, the
federated resource ETag and collection change tag remain unchanged because
they are derived only from the stable federated href and effective resource
content.  Changes to masked candidates or to calendars the user cannot read
do not affect that user's ETags, collection tag or sync delta.

## Synchronization

The `sync-collection` REPORT on the federated collection returns an opaque
federation sync token.  The token record is persisted under
`<state_folder>/sync-tokens/` and contains:

* the original user;
* the federation calendar `id` and path;
* the expiry time;
* the effective `federated href -> ETag` snapshot from that cursor.

Tokens survive a Radicale restart.  An unexpired token remains usable after
changing source order, adding or removing sources, or restarting with new
rights rules, as long as it belongs to the same user and same federated
calendar.

On a sync from an old token:

* new or content-changed winners are returned with their current resource;
* UIDs that no longer have a readable winner are returned as `404`
  responses at their original federated addresses;
* an unchanged effective view returns an empty change set and the current
  token;
* expired, malformed, unknown, cross-user or cross-calendar tokens produce
  HTTP `403` with `D:valid-sync-token`, matching ordinary CalDAV sync
  failure behavior.

The server takes the global multifilesystem read lock while building the
complete source snapshot.  A concurrent cross-calendar `MOVE` takes the
corresponding write lock, so a federated read cannot combine the states
before and after that move.

## Read-only behavior

The federated endpoint accepts:

* `OPTIONS`;
* `PROPFIND`;
* `REPORT`;
* `GET`;
* `HEAD`.

`PUT`, `DELETE`, `MKCOL`, `MKCALENDAR`, `PROPPATCH`, `POST`, `MOVE`,
`COPY`, `LOCK` and other state-changing methods are refused on federated
paths.  The federation layer never writes to its virtual address or to a
source through that address.  Ordinary physical calendars and address
books retain their existing read, write, move, copy and synchronization
behavior.

## Reproducible HTTP acceptance case

The repository includes a standard-library HTTP acceptance script:

```bash
python3 examples/federation/run_http_cases.py
```

It creates a temporary Radicale home with:

* stage, rehearsal, lighting, archive and deletion calendars;
* shared UIDs with different dates and a recurrence/timezone fixture;
* two readers with separate initial sync credentials;
* a rights file that is changed and a real server restart;
* checks for collection `PROPFIND`, `GET`/`HEAD`, calendar queries,
  multiget, sync deltas, stable addresses, write refusal, source deletion
  takeover, source-list removal, source-file rename stability, token
  scope/expiry, ordinary source writes/moves and restart persistence.

Use `--workdir` to keep the generated configuration, fixtures, token store
and server logs:

```bash
python3 examples/federation/run_http_cases.py \
  --workdir /tmp/radicale-federation-http-case
```

If Radicale and its dependencies are not installed for the active Python
interpreter, install the project first (`python3 -m pip install -e .`) or
provide a `PYTHONPATH` containing the repository and the runtime
dependencies.  The script starts `python3 -m radicale -C <workdir>/config.ini`
and prints `SUCCESS: ... passed, 0 failed` on success.

The headline assertion is that, after the rights change and restart:

* reader 1 loses access to the high-priority stage calendar and its old sync
  token returns the Monday rehearsal candidate at the same federated href;
* reader 2 loses access to stage and rehearsal and its own old token returns
  the Wednesday lighting candidate at that same href.

## Manual client setup

In a CalDAV client, add a calendar subscription using the federated
collection URL and the same credentials used for the source calendars.  Do
not subscribe to each source separately if the goal is the merged view.
The client should perform normal `PROPFIND`, `REPORT` and sync operations;
the server presents the federated calendar as a standard `VCALENDAR` with
`VEVENT` support and a sync report.
