# OpenReader — Technical Design & ERD

Status: reflects the app as built (2026-09-06 — auth section rebuilt on trusted-header SSO; everything else last touched 2026-08-31). Companion to `docs/PRD.md`.

## 1. Architecture overview

```
┌─────────────────────────┐        ┌──────────────────────────────────┐
│  Frontend (React/Vite)   │  HTTP  │  Backend (Starlette, Python)      │
│  3-pane UI, dark/light,  │◄──────►│  Sync request handlers only —     │
│  responsive drawer        │  /api  │  no request ever does network     │
└─────────────────────────┘        │  I/O except /api/refresh, /api/img,│
                                    │  and /api/articles/:id/summarize   │
                                    └──────────────┬─────────────────────┘
                                                    │
                        ┌───────────────────────────┼───────────────────────────┐
                        ▼                           ▼                           ▼
              ┌──────────────────┐       ┌──────────────────┐        ┌──────────────────────┐
              │ RSS connector     │       │ IMAP connector    │        │ app/summarize.py       │
              │ httpx + defusedxml│       │ imaplib, app       │        │ `claude` CLI subprocess│
              │ conditional GET   │       │ password auth      │        │ off the event loop     │
              └──────────────────┘       └──────────────────┘        │ (asyncio.to_thread)     │
                        │                           │                └──────────────────────┘
                        └───────────────┬───────────┘                           │
                                        ▼                                        ▼
                              ┌────────────────────┐                  ┌──────────────────┐
                              │  Ingest pipeline     │                  │  articles.        │
                              │  rules → dedup →     │                  │  llm_summary_html │
                              │  persist              │                  └──────────────────┘
                              └────────────────────┘
                                        │
                                        ▼
                              ┌────────────────────┐
                              │  SQLite (WAL)        │
                              │  sources / articles   │
                              └────────────────────┘
```

Key architectural rule: **the request path never blocks on external I/O**
except the endpoints that are inherently about triggering external work
(`/api/refresh`, `/api/img`, `/api/articles/:id/summarize`). Everything
else — article list, sources, config — is a local SQLite read.

## 2. Backend module map

```
backend/app/
├── main.py            # Starlette app factory, route table
├── asgi.py             # production entrypoint (uvicorn app.asgi:app)
├── settings.py         # env-driven paths (DB, config, media, IMAP
│                        # host/user/password, readonly-config flag;
│                        # AUTH_PASSWORD_HASH/SESSION_SECRET are the old
│                        # app-layer login's config, unused since 2026-09-05
│                        # (see auth.py, pchauth/) but not yet deleted)
├── config.py            # msgspec Config/Source/Rule structs, YAML
│                        # parse+validate+serialize (to_yaml),
│                        # credential-key guard (see §5)
├── auth.py               # READER_AUTH_MODE → pchauth AuthConfig
│                         # (load_auth_config/auth_configured), plus the
│                         # old bcrypt/session-cookie functions kept only
│                         # as a documented rollback path — nothing calls
│                         # them (see §5's trusted-header entry)
├── pchauth/              # trusted-header identity package, shared in
│                         # shape (not by import) with Summra's copy:
│                         # core.py (Identity, is_allowed), config.py
│                         # (AuthConfig, load_config), starlette_adapter.py
│                         # (PchauthMiddleware) (see §5)
├── useradm.py            # account admin CLI (`python -m app.useradm`);
│                         # `link <username> <email>` attaches a trusted-
│                         # header email to a pre-existing password-era
│                         # account, so it's reachable via SSO too; lives
│                         # here, not in scripts/, because deploy.sh only
│                         # ships backend/app to the VM
├── db.py                # schema (see §3), WAL connection factory
├── store.py             # read/write helpers used by the API layer,
│                        # every one scoped to an account (see §5) —
│                        # unaffected by the identity-source change, still
│                        # takes a user_id regardless of where it came from
├── connectors/
│   ├── base.py           # NormalizedEntry — the shape every connector emits
│   ├── rss.py             # Atom/RSS2.0/RDF parser (defusedxml)
│   ├── dates.py           # RFC822 + ISO8601 -> canonical UTC ISO string
│   ├── http_fetch.py       # conditional-GET wrapper (ETag/Last-Modified)
│   └── imap.py               # IMAP client + MIME parser, app-password
│                              # auth — type=imap, the only newsletter
│                              # connector (see §5 for why)
├── ingest/
│   ├── rules.py             # regex include/exclude engine (pure)
│   ├── dedup.py              # URL canonicalization + content hash (pure)
│   ├── textutil.py            # excerpt extraction, sanitize, image-proxy
│   │                          # rewrite, newsletter-HTML whitespace tightening
│   ├── extract.py             # Trafilatura article extraction and CSS selector overrides
│   ├── hydrate.py              # per-article full-text fetch (once, ever);
│   │                            # hydrate_article (on-open) + hydrate_pending
│   │                            # (batch, called from refresh)
│   └── refresh.py               # orchestrates one sync refresh pass;
│                                 # also reconcile_read_state() (§5)
├── summarize.py         # `claude` CLI subprocess wrapper for on-demand
│                        # article summarization — zero tools, no jobs/
│                        # polling, a single synchronous call
└── api/
    ├── _common.py             # current_user_id() (read-path, None-safe
    │                          # under `optional` mode) vs. require_user_id()
    │                          # (write-path, raises for a 401 rather than
    │                          # writing under None/a default) — see §5
    ├── sources.py, articles.py, refresh_api.py, config_api.py,
    │ images.py, auth_api.py   # thin Starlette handlers over the above
```

Design rule followed throughout: **pure logic is separated from I/O** and
every I/O boundary (HTTP fetch, IMAP socket, subprocess call) is injectable
in tests via a `Fetcher`/`Runner`-style callable parameter, so the entire
pipeline is unit-tested without a real network call or subprocess spawn.
247 backend tests, zero of which touch the network.

## 3. Data model (ERD)

```mermaid
erDiagram
    sources ||--o{ articles : "has many"
    users ||--o{ article_states : "has many"
    articles ||--o{ article_states : "has many"

    sources {
        int id PK
        text key UK "stable identifier from config"
        text type "rss | imap | web"
        text title
        text folder
        text url "null for imap; the scraped page for web"
        text etag "RSS conditional-GET cache"
        text last_modified
        text last_fetched_at
        text last_error
        text last_error_at
    }

    articles {
        int id PK
        int source_id FK
        text guid "unique per source; feed guid or email Message-Id"
        text url
        text canonical_url
        text title
        text author
        text published_at "canonical UTC ISO-8601, see connectors/dates.py"
        text fetched_at
        text excerpt "boilerplate-filtered, ~900 chars"
        text content_hash "sha256(canonical_url + normalized title)"
        text matched_rule "which include/exclude rule let this through"
        text origin "feed | email"
        text hydrated_at "lazy full-text fetch completed"
        text hydrate_failed_at "last failed full-text fetch (retried on a backoff)"
        int hydrate_attempts "full-text fetch attempts; gives up at 4"
        text llm_summary_at
        text content_html "sanitized, images rewritten through /api/img; LAST by design"
        text llm_summary_html "sanitized; cached forever once generated; LAST by design"
    }

    users {
        int id PK
        text username UK "COLLATE NOCASE; legacy, still NOT NULL"
        text password_hash "bcrypt; legacy, unused since 2026-09-05"
        text created_at
        text password_changed_at
        text email "added 2026-09-05; trusted-header identity"
        text subject "added 2026-09-05; reserved, unused"
        text name "added 2026-09-05; reserved, unused"
    }

    article_states {
        int user_id PK_FK
        int article_id PK_FK
        bool is_read "absent row == unread"
        text read_at
        bool is_starred "absent row == unstarred"
    }
```

Notes on choices that aren't obvious from the columns alone:

- **`UNIQUE(source_id, guid)`** on `articles` is the entire dedup
  mechanism for re-ingestion: a refresh that sees the same guid again is a
  no-op insert, which is also what makes refresh idempotent and cheap to
  run repeatedly.
- **`job_id`/`citations_json` columns and the `jobs` table were dropped
  2026-08-14** (topic-generation removal, see docs/WORKLOG.md) — confirmed
  zero rows/zero `origin='llm'` articles in production before dropping, so
  this was a clean removal via `ALTER TABLE ... DROP COLUMN` /
  `DROP TABLE`, not a lossy one. `db.py`'s `init_schema()` still has no
  general migration framework — this was a one-off, same idempotent-guard
  pattern as the `ADD COLUMN` helper it sits next to.
- **`users.email`/`subject`/`name` were added additively 2026-09-05, not a
  replacement of `username`/`password_hash`** — unlike Summra (which had 0
  rows and could drop-and-recreate), this app had real household accounts
  with real usernames already, so `_add_column_if_missing` just grows the
  table. `password_hash` still exists and is still `NOT NULL DEFAULT ''`,
  but nothing reads it any more (`auth.py`'s `verify_password` is unused —
  see §5). `upsert_user_by_email()` creates a *new* row for a first-seen
  email (using the email as `username` too, since that column is still
  `NOT NULL UNIQUE`) rather than merging into an existing password-era
  account — linking an existing account to an email is a deliberate,
  manual step (`useradm link <username> <email>`), not automatic.
- **Read and starred state is per-account, in `article_states`** (added
  2026-08-31; these were columns on `articles` before). Feeds are shared —
  one `feeds.yaml`, one `sources`/`articles` row per thing, one cached
  summary — because the household reads the same feeds; only what a
  *person* did to an article is private to them.
- **A missing `article_states` row means unread and unstarred**, rather
  than every account getting a row per article at ingest. That's what lets
  a newly created account start with the whole existing backlog unread at
  zero write cost, and keeps the table proportional to what people touch
  instead of accounts × articles. The cost is that "unread" is no longer
  indexable — it's partly the *absence* of a row — so read queries drive
  from `articles` (ordered by `idx_articles_pub`) and probe state by
  primary key per row. Fine at this size; the escape hatch if `articles`
  ever gets large is to denormalize `source_id` into `article_states` and
  compute unread as `count(articles) − count(read states)`. The starred
  view is the exception and inner-joins, driving off
  `idx_article_states_starred` over one account's handful of rows.
- **`content_hash`** is *not* currently used for cross-source duplicate
  detection (e.g. the same story from two outlets) — it's indexed for a
  future dedup pass but the only active dedup key today is `(source_id,
  guid)`.
- **`published_at` is always normalized to UTC ISO-8601** at ingest time
  (`connectors/dates.py`), specifically because RSS 2.0's RFC822 dates
  (`Tue, 11 Aug 2026 05:30:24 +0000`) and Atom's ISO-8601 dates sort
  incorrectly against each other as raw strings — this was a real bug
  found and fixed mid-build (see WORKLOG).
- **No migration framework** — `db.py`'s schema is `CREATE TABLE IF NOT
  EXISTS` only, a no-op against an already-existing table. Adding
  `llm_summary_html`/`llm_summary_at` needed an idempotent `ALTER TABLE
  ... ADD COLUMN` in `init_schema()` (guarded by catching "duplicate
  column name") so an already-deployed database picks up new columns on
  its next restart. Same approach whenever a column is added in the
  future. The 2026-08-31 multi-user migration is the largest thing that
  pattern has carried: `_migrate_per_user_state()` detects "not yet
  migrated" by the legacy columns still existing, copies every read-or-
  starred row into `article_states` for account 1, then drops the columns.
  Two things there are load-bearing — the three indexes referencing those
  columns must be `DROP INDEX`ed *first* (SQLite refuses to drop an
  indexed column, and the error it raises isn't the "no such column" the
  drop helper tolerates, so it would crash startup), and the backfill is
  an `ON CONFLICT DO NOTHING` upsert so a crash between backfill and drop
  simply re-runs harmlessly on the next boot.

## 4. API surface

There is no `/api/login`/`/api/logout` any more (§5) — `PchauthMiddleware`
resolves identity from `X-Remote-Email` on every request instead. Every
route is reachable anonymously under `optional` mode (this deployment's
default); reads resolve to an anonymous/default view, writes 401 via
`require_user_id` (`api/_common.py`). Under `required` mode, an anonymous
request never reaches a handler at all — the middleware 401s it first.

| Method & path | Purpose | Blocking I/O? |
|---|---|---|
| `GET /api/me` | `{id, username, auth_enabled}` — `id: null` for an anonymous request under `optional` mode (not an error; the frontend renders a signed-out browsing state, not a forced login screen). Under `required` mode this is unreachable anonymously. `auth_enabled` reflects whether this deployment configures login at all (`READER_AUTH_MODE != 'off'`), regardless of whether *this* request is signed in | User-row fetch runs off the event loop (`asyncio.to_thread`) — one of several calls the frontend fires in parallel on cold open |
| `GET /api/sources` | List sources with unread counts, filtered to keys present in the live config — a source removed from `feeds.yaml` stops appearing here immediately, even though its DB row and articles aren't deleted (§5) | No |
| `POST /api/sources` | Structured add-source, any type (rss/imap/web) (validates, writes YAML, creates DB row) | No |
| `GET /api/sources/:id` | Full detail for one source (url/query/mailbox_folder/fetch_full_text/rules) — `list_sources` deliberately omits these; backs the edit form's pre-fill | No |
| `PUT /api/sources/:id` | Edit a source's fields in place; `key`/`type` locked to the existing entry regardless of what's sent (§5) | No |
| `DELETE /api/sources/:id` | Remove from config only — DB rows/articles untouched, same behavior as a raw-YAML removal (§5) | No |
| `POST /api/sources/:id/mark-all-read` | Bulk-mark every unread article on one source | No |
| `GET /api/articles` | List articles (`view=all\|unread\|starred`, `source_id`, `folder`, `limit`=50 default max 200, `offset`); rows omit `content_html`/`llm_summary_html` (never rendered by the list view) in favor of a computed `has_summary` bool — `GET /api/articles/:id` still returns the full row | No |
| `GET /api/articles/:id` | Article detail; triggers lazy full-text hydration if applicable | One-time per article, but off the event loop (`asyncio.to_thread`, §5) — doesn't block other requests |
| `POST /api/articles/mark-all-read` | Bulk-mark every unread article across every source (registered ahead of `:id` in the route table, or it'd be swallowed by that pattern) | No |
| `POST /api/articles/:id/read` | Mark read (idempotent, one-directional) | No |
| `POST /api/articles/:id/toggle-read` | Manual read/unread toggle | No |
| `POST /api/articles/:id/star` | Toggle starred | No |
| `POST /api/articles/:id/summarize` | On-demand summary via `claude -p` (sonnet, hardcoded); cached forever once generated — returns the cached value with no subprocess call on repeat requests; 404 if `llm.enabled=false` | Runs off the event loop (`asyncio.to_thread`, §5) — a single call is ~5-20s |
| `GET /api/llm-status` | `{"enabled": bool}` — lets the frontend hide the Summarize button entirely rather than showing one that would just 404 | No |
| `POST /api/refresh` | Refresh (`?source=key` for one); RSS fetches concurrently (bounded pool), overlapped with IMAP running sequentially over one shared connection (§5). Responds once new articles are stored; full-text hydration continues on a background thread (§5) | Runs off the event loop (`asyncio.to_thread`, §5) — doesn't block other requests; bounded by the slowest single feed (~2-4s typical) |
| `GET/PUT /api/config` | Read/write `feeds.yaml` (validates on write); `PUT` also runs `reconcile_read_state` (§5) before responding | No |
| `POST /api/webfeed/preview` | Web feed builder: fetch a pasted URL (SSRF-checked each hop, 3 MB cap), return `{final_url, page_title, feed_links, candidates:[{selector, custom, count, items}]}`. Signed-in only (401 anonymous); writes nothing — following is `POST /api/sources` with `type: web` + `item_selector` | Runs off the event loop (`asyncio.to_thread`) |
| `GET /api/img` | Image proxy (strips Referer, sidesteps hotlink protection) | SSRF-check DNS lookup runs off the event loop (`asyncio.to_thread`, §5); the actual fetch is async `httpx` |

## 5. Key technical decisions (and why)

**Synchronous, manual refresh — no scheduler.** Simpler to reason about
and test; the per-source report (`fetched/new/filtered/error`) is the
thing that actually matters when tuning regex rules, and you only get that
naturally from a synchronous, on-demand call.

**RSS sources fetch concurrently (bounded thread pool); IMAP sources
fetch sequentially over one shared connection; the DB write path stays
single-threaded regardless.** Measured live, 2026-08-13: 9 sequential RSS
fetches took 7.7s with no single dominant outlier — just ordinary
per-host TLS+network latency, paid one at a time. `refresh_source`
(RSS)'s logic is split into a fetch half (`_rss_fetch_only`, pure network
I/O, safe on a pool worker) and a persist half (`_persist_rss_result`,
all DB writes, always on the calling thread) because `sqlite3` connections
default to `check_same_thread=True` — persistence can never move to a
worker thread, only the fetch can. `refresh_all()`'s whole call also runs
via `asyncio.to_thread` from the API layer (own SQLite connection, same
pattern as the SSRF-guard and hydration fixes above) — proven live to
matter, not assumed: a request fired 0.3s into a refresh, before that fix,
sat blocked for the remaining 8.4s before uvicorn's single event loop
could serve anything else. Since 2026-10-17 the RSS pool is 16 wide (one
wave for a typical config instead of two at 6), and its fetches are
submitted *before* the IMAP pass and persisted after it, so the two
network phases overlap while every write still happens on one thread.

IMAP briefly went through the same per-source-concurrent shape RSS uses
(`_refresh_imap_batch`, one connection per source via a `connect_fn`
factory, opened concurrently) but was reverted the same day: IMAP is a
stateful protocol, so parallelizing meant every refresh opened as many
fresh TLS+LOGIN sessions as there were IMAP sources, from one datacenter
IP — indistinguishable from abuse to Gmail's IMAP servers, which respond
by silently stalling the connection (accept the handshake, never answer
LOGIN) rather than erroring, hanging the request forever since
`imaplib.IMAP4_SSL` also had no socket timeout at the time. Two fixes
landed together: `connect()` now passes an explicit `timeout` so a stall
fails instead of hanging, and `_refresh_imap_sequential` opens one
connection via `connect_fn` and reuses it across every IMAP source in the
refresh — fewer logins, indistinguishable from a normal mail client. As of
2026-08-14 it's also one SEARCH per distinct mailbox folder shared across
those sources, not one per source — see the "one shared SEARCH/FETCH pass"
entry below. See docs/WORKLOG.md, 2026-08-13 and 2026-08-14.

**Full-text extraction succeeds at most once, and (as of 2026-08-14) mostly
happens during refresh, not on open.** A stored `hydrated_at` ends it; each
fetch has a hard 5s timeout that falls back to the feed's own summary rather
than erroring. Until 2026-12-26 a failure was final too; now
`hydrate_failed_at` is the last failure's time and `hydrate_attempts` counts
tries, and a failed article is retried 15 min, 1 h and 6 h after its
successive failures, then given up on after 4 attempts. Each failure is
logged (`HYDRATE ...` on stderr) with its URL and cause. Originally purely
lazy (fetched only on `GET /api/articles/:id`, paying a live ~5s cost on
first open); `refresh_all` now also calls `hydrate_pending` at the end of
each refresh, hydrating up to 100 eligible articles per source-scoped
refresh across a bounded 6-way thread pool, so most opens hit an
already-hydrated row instead of fetching live. `GET /api/articles/:id`
keeps its own on-open call as the fallback for anything `hydrate_pending`
hasn't gotten to yet (batch limit, or a source not covered by the
triggering refresh). See docs/WORKLOG.md, 2026-08-14 (cont.).

Since 2026-10-17, `POST /api/refresh` calls `refresh_all(hydrate=False)`
and hands the batch to `hydrate_in_background`: a single-flight daemon
thread (a refresh arriving mid-batch queues one more pass instead of
starting a second batch), 10 workers sharing one pooled `httpx.Client`.
Hydration was ~90% of a refresh's wall time in the benchmark. It is still
only ever started by a refresh someone asked for, never by a timer, and
it writes only at the end, so a restart mid-batch loses nothing. Direct
`refresh_all()` callers (tests, tooling) keep the old inline behavior.

**`articles.content_html`/`llm_summary_html` are the last columns, on
purpose.** A row with a tens-of-KB body spills into an overflow-page
chain, and SQLite can only reach a column stored after the body by
walking that chain. ADD COLUMN had left the bodies mid-row, so every list
query (which never selects them) paid for them anyway: on a 5k-article
copy, an Unread page read 245 pages, now 95; All items 184, now 34.
`db._move_bodies_to_row_end` rebuilds the table on startup whenever the
bodies aren't last, so a later ADD COLUMN (which appends after them) is
moved ahead of them on the following start. That rebuild copies into the
`SCHEMA` definition, so a new column must be declared there too, ahead of
the two bodies, or startup fails loudly rather than dropping it.
`has_summary` reads `llm_summary_at` for the same reason.

**Image proxy (`/api/img`) is mandatory, not optional.** Several real
feeds (dapenti.com/xilei, discovered mid-build) hotlink-protect their
images on `Referer` — a direct `<img src>` from our own origin gets
silently blocked. Routing every image through the server sidesteps that
and also avoids leaking the reader's IP/referrer to third-party hosts on
every article view.

**`claude` CLI subprocess, not the Anthropic API.** Article summarization
runs against the user's Claude subscription via OAuth (keychain), not
`ANTHROPIC_API_KEY`. Two invariants protect that: never pass `--bare` (its
own docs: under `--bare`, OAuth/keychain are never read — only
`ANTHROPIC_API_KEY`), and the API key is explicitly scrubbed from the
child environment regardless. `--tools ""` disables all tools — the
article's text is handed to the model directly, nothing to research — so
there's no permission-mode question to answer either. On the VM, this
also meant `openreader.service`'s `PATH` had to include the CLI's actual
install location and `MemoryMax` had to be raised well past a single
call's own ~300MB peak RSS — see docs/WORKLOG.md, 2026-08-14.

**IMAP refresh is scoped incrementally, not a fixed re-query.** A source's
configured `query` (e.g. `from:x@example.com newer_than:30d`) only bounds
the *first* refresh's window. Every refresh after that computes SEARCH
SINCE from the source's `last_fetched_at`, minus a one-day overlap (IMAP
SEARCH SINCE is date-only, no time-of-day, so the overlap has to be a
whole day rather than a few minutes) — a routine refresh SEARCHes only
messages since it last ran instead of re-walking the source's entire
configured window every single time. Re-seeing a message id in that
overlap is a no-op, not a duplicate, since persistence already dedupes on
the parsed message's Message-Id.

**One shared SEARCH/FETCH pass per mailbox folder, not one per source
(2026-08-14).** `refresh_imap_sources` (`ingest/refresh.py`) groups every
IMAP source by `mailbox_folder`, issues a single `SEARCH SINCE <bound>`
per group, `FETCH`es each returned message exactly once regardless of how
many sources it ends up matching, then applies each source's own
`from:`/`subject:` query tokens *locally* (`imap_connector.matches_query`,
matching the whole decoded From header the way IMAP's own FROM SEARCH
does — not just the display name `NormalizedEntry.author` narrows to) and
the regex rules engine, same as before. Replaces N `SEARCH` round-trips
with 1 per folder — at the cost of `FETCH`ing a message that ends up
matching no configured source, which per-source server-side `SEARCH`
never did. A reasonable trade for this app's intended shape: a dedicated
newsletter mailbox where ~every message matches something.

The shared bound is `min` of the group's per-source `since` values, not
`max`, capped at `_IMAP_SEARCH_LOOKBACK_CAP_DAYS` (7 days) either way.
`min` matters for correctness, not just symmetry: a source's own `since`
check after the fetch can only *narrow* what it accepts, never
retroactively pull in a message the shared SEARCH never returned — so
scoping the SEARCH to the most-recently-synced sibling (`max`) would
silently and permanently skip a newly-added source's intended backfill,
not just delay it, since that source's `last_fetched_at` still advances to
`now` regardless. In steady state, every source in a group already shares
the same `last_fetched_at` (a joint refresh stamps them all at once), so
`min` and `max` are identical and this costs nothing — it only reaches
further back than `max` for a source that's genuinely behind (just added,
or its last refresh errored without advancing), and even then no further
than the 7-day cap, so one straggling wide-default source can't force a
full 30-day re-SEARCH+FETCH of a shared folder on every routine refresh.

**Article list is paginated at the API, not truncated.** `GET
/api/articles` defaults to `limit=50` with an `offset` param; the frontend
uses `useInfiniteQuery` and a "Load more" affordance rather than fetching
everything at once or (the bug this replaced) silently showing only the
first 50 with no way to reach anything past it.

**Reader state persists through two independent layers, not one.** Which
article/view is open lives only in frontend React state, so any reload —
including one the app never gets a chance to react to, like iOS reclaiming
a backgrounded tab's memory — would otherwise drop it. State is mirrored
into both the URL (`history.replaceState`, `?sel=...&article=...`) and
`sessionStorage` on every change. Neither is redundant: the URL layer
gives a shareable/bookmarkable link, but on iOS, third-party browsers
(Chrome, Firefox, Edge — all required by Apple to run on WKWebView) don't
reliably sync `replaceState` calls back to their own native
tab-restoration bookkeeping, so a reload can revert to an older URL
snapshot than the page's actual last state. `sessionStorage` has no
dependency on the navigation stack at all, so it survives that gap; the
URL stays as the primary/shareable source when both are available (`App.tsx`,
`parseSelectionFromQuery` / `readStoredViewState`).

**Nested `<table>` layout in email content gets contained, not stripped.**
HTML newsletters nest tables several levels deep for both padding
(a real, common authoring pattern) and pure spacer chains (empty, no real
purpose). Rather than extracting content out of that structure (e.g. a
readability-style density-scored rewrite — considered, but risks silently
dropping real content that doesn't score as dense prose, and this app's
existing `ingest/extract.py` readability heuristic isn't wired up for
table-laid-out input today), the reader keeps the original DOM and patches
specific failure shapes as they're found live: tables become independently
scrollable blocks capped at 100% width (mobile overflow), only the
outermost table in a nest keeps a visual-break margin (nested padding
tables would otherwise compound into large blank gaps), and fully empty
table chains are pruned the same way empty `<p>` spacers are
(`ingest/textutil.tighten_newsletter_whitespace`).

**Image proxy re-validates every redirect hop, not just the original
URL.** Found while evaluating internet-facing deployment: `/api/img` took
any URL from an unauthenticated request and fetched it server-side with
`follow_redirects=True` — a direct forwarder into the host's own
localhost or a cloud provider's internal metadata network if pointed at
one. `_assert_safe_url` resolves the hostname and rejects loopback,
private, link-local, multicast, and reserved addresses; `follow_redirects`
is replaced with a manual loop (capped at 3 hops) that re-runs the same
check on every `Location` header, since a redirect from an otherwise-public
host is exactly how the direct check gets bypassed. Known accepted gap:
this isn't atomic with the actual connection, so a DNS record that changes
between the check and httpx's own connect (rebinding) isn't covered —
closing that needs a custom transport pinning the resolved IP, out of
scope for what's actually been seen against open image proxies in the
wild.

**`feeds.yaml` fields are checked against a credential-shaped-key
denylist at parse time.** `GET /api/config` serves the file's raw
contents unauthenticated by design (the structured "Add source" UI and
the raw-YAML editor both round-trip through it). msgspec's `Config`
struct silently *drops* unknown fields on convert rather than rejecting
them — verified directly, not assumed — so a `password:`/`token:`/etc.
key smuggled into a source would previously have been accepted, silently
stripped from the parsed `Config`, but still sitting in the file on disk
and re-served by the next `GET`. `_check_no_credentials` runs against the
raw parsed YAML dict, before struct conversion would hide the problem,
and `parse_config` raises `ConfigError` rather than allowing the write.

**`READER_READONLY_CONFIG` is a deployment-time flag, not a permission
system.** By default v1 has no auth requirement — `PUT /api/config` is
reachable by anyone who can reach the port. That's an acceptable LAN-only
default, but not once the app is reachable from the internet: the same
endpoint can rewrite the entire source list *and*, since it also assigns
`app.state.config`, flip `llm.enabled` back on at runtime regardless of
what's on disk. Two ways to close that gap, both legitimate depending on
what's in front of the app: set the flag (hard-403, edit config via SSH
instead — what a deployment with no auth layer at all should do), or put
real auth in front of the whole app and leave the flag unset, since the
endpoint is no longer anonymously reachable. The VM deployment moved from
the former to the latter on 2026-08-13 (initially Apache Basic Auth, then
the app-layer login described below, same day). **As of 2026-09-05/06**
the "whole app" is no longer behind a login (`optional` mode allows
anonymous reads) — what actually keeps this flag safely unset now is
`PUT /api/config` specifically being `require_user_id`-gated, not the app
as a whole; see §7.1's identity bullet for the live picture.

**App-layer login (`app/auth.py`), live 2026-08-13 → 2026-09-05, replaced
by trusted-header SSO.** History, for context: Apache Basic Auth's
`WWW-Authenticate` popup turned out to be invisible to Chrome's
password-manager save UI (that only hooks real `<form>` submissions), and
its credential cache is an in-memory, browser-session/tab-lifetime thing
mobile Chrome discards aggressively on backgrounding — no server-side knob
extends it, so the login prompt reappeared very frequently on mobile.
`AuthMiddleware` (now deleted) replaced it with a stateless,
HMAC-signed session cookie and a bcrypt password check — the functions
survive in `auth.py` (`verify_password` through `clear_session_cookie`)
purely as a documented rollback path; nothing calls them.

**Superseded 2026-09-05/06: trusted-header SSO via `pchauth`.** Identity
now comes from a shared Apache reverse-proxy vhost running
`mod_auth_openidc` against Google — the same gateway fronting `/pages/`
and Summra on `wordpress-2-vm` — which forwards a trusted `X-Remote-Email`
header once a session already exists (e.g. from signing in at
`pengyaochen.com/pages`). This app never runs an OAuth flow of its own and
has no login form; `PchauthMiddleware` (`app/pchauth/starlette_adapter.py`)
resolves `request.state.user_id` on every request from that header:

- `READER_AUTH_MODE` unset or `off`: every request maps to `DEFAULT_USER_ID`
  (reproduces pre-pchauth no-login behavior; there's no Apache gateway in
  local/dev to supply anything).
- No header + `optional` (this deployment's setting): anonymous —
  `current_user_id()` returns `None`, request proceeds; reads render a
  signed-out/public browsing state (see PRD, anonymous read-only mode).
- No header + `required`: 401 immediately, before any handler runs.
- Header present but email not in `READER_ALLOWED_EMAILS`: 403.
- Header present and allowed: `upsert_user_by_email()` resolves/creates
  the row, `request.state.user_id` is set.

**A real Apache-layer bug delayed this from working at all for six hours
of debugging (2026-09-06):** `<Location /reader/>` used `Require all
granted`, which is a documented Apache 2.4 core optimization — if
authorization succeeds unconditionally, Apache's core skips invoking any
authentication module at all, including `mod_auth_openidc`. So
`X-Remote-Email` was never injected even for a genuinely signed-in
session; nothing in this app was ever broken. Fixed to `Require
valid-user` (`OIDCUnAuthAction pass`, set vhost-wide, is the separate
mechanism that still lets an anonymous request through untouched). Full
incident write-up: `docs/WORKLOG.md`, 2026-09-06 entries, and the vault's
`wordpress-vm-pages-setup.md`.

**Read-only anonymous UX (2026-09-06):** the sidebar's "Sign in with
Google" link — a plain `<a href="/">`, never wired to any click handler or
OAuth code — was removed entirely rather than fixed, since this app has no
sign-in action of its own to offer (see PRD §5's non-goals update). In its
place: a friendly banner for anonymous visitors describing the read-only
scope, and every mutating control (Refresh, Settings, mark-all-read)
either removed outright or, for the reader toolbar's Star/Summarize/Pull-
full-article icons, intercepted client-side with a `.toast` explanation
instead of firing the request (critically, `onSummarize` never reaches the
`claude` CLI subprocess call for an anonymous click — that path is
LLM-billed). Auto-mark-read on opening an article and the `m`/`r` keyboard
shortcuts are silently no-ops when anonymous, since there's no control to
attach an explanation to and a toast on every article open would be its
own bad UX. `frontend/src/App.tsx`, `Sidebar.tsx`, `index.css`.

**Multiple accounts, one shared feed list (2026-08-31).** Two people
reading one deployment need separate read and starred state and nothing
else separate — so `users` and `article_states` were added (§3), every
`store.py` helper takes an account id, and `config/feeds.yaml`,
`sources`, `articles` and cached summaries all stay global. Consequences
worth naming:

> The three bullets immediately below describe the 2026-08-13→09-05
> password/session-cookie design. They're historical — accurate for the
> dead rollback code path in `auth.py`, not for the live trusted-header
> identity source — kept because the reasoning (why a cookie carries an
> id, why the secret/hash pairing worked the way it did) doesn't apply to
> pchauth but might matter again if this app ever needs `self_oidc` (its
> own direct OIDC client, deferred per the consolidated-login design spec).

- *The session cookie carries the account id* — payload is
  `"<user_id>:<expiry>"` with the HMAC over both, so one account's cookie
  can't be edited into another's. Pre-multi-user cookies (`"<expiry>"`,
  no identity) are rejected rather than attributed to account 1; honoring
  them would make account separation bypassable by holding a stale
  cookie. Cost is one extra login each, once. **Live equivalent:** there's
  no cookie of this app's own any more — `request.state.user_id` is
  resolved fresh from `X-Remote-Email` every request, so there's nothing
  to forge or replay in the first place.
- *Passwords moved into the DB.* `READER_AUTH_PASSWORD_HASH` is now a
  first-run seed for the auto-created account and nothing more;
  `app/useradm.py` manages passwords after that. Which means whether a
  login is required now keys off `READER_SESSION_SECRET` **alone** — the
  old "exactly one of the two set fails closed" rule is gone with the
  pair it checked. Keeping the hash in that condition would have been
  worse than losing the check: it's consumed once and then dead, so
  tidying the stale line out of the env file would silently unlock an
  internet-facing deployment. `build_production_app()` prints a loud
  stderr warning instead when a multi-account DB starts with no secret.
  **Live equivalent:** whether login is required keys off `READER_AUTH_MODE`
  (`off`/`optional`/`required`); `READER_AUTH_PASSWORD_HASH`/
  `READER_SESSION_SECRET` are unread by any live code path.
- *A password change does not end existing sessions*, since the cookie
  holds only an id and an expiry. A `users.session_epoch` column checked
  per request would fix that properly, and was rejected: it puts a DB
  read on a deliberately stateless, zero-lookup verification path to
  defend a threat model (revoking a stolen cookie without touching the
  secret) that a two-person household reader doesn't have. Rotating
  `READER_SESSION_SECRET` already invalidates everything. **Live
  equivalent:** revocation is the shared gateway's problem now — ending a
  session means signing out at the Apache layer (or, for this app
  specifically, removing the email from `READER_ALLOWED_EMAILS`, which
  takes effect on the next request with no session to invalidate).
- *`reconcile_read_state` sweeps for every account.* Being out of config
  scope is a property of the config, not of a person, so a removed source
  marks read for everyone still holding it unread — but it returns the
  count of distinct *articles*, not of `(user, article)` rows written, so
  the `reconciled` number in API responses keeps its human meaning
  instead of multiplying with the account count.
- *Summaries stay shared and unattributed.* Either account can spend the
  household's `claude` quota on a summary the other then reads for free,
  and neither can regenerate the other's — consistent with the existing
  "cached forever, no regenerate path" design.

**`type: imap` is the only newsletter connector — a `type: gmail` OAuth
connector existed early on and was fully removed 2026-08-13.** Discovered
when planning an unattended deployment: any app in "Testing" publishing
status — which personal/hobby OAuth clients stay in indefinitely — has
every refresh token revoked after 7 days, and escaping that for a
*restricted* scope like `gmail.readonly` requires full Google verification
plus a paid CASA security assessment. Re-running a one-time OAuth consent
script by hand every week is viable on a laptop, not on a box meant to run
unattended, so `type: gmail` never had a realistic path to working on the
VM. `connectors/imap.py` authenticates with an app password over plain
`IMAP4_SSL` instead — no token, no expiry, no Cloud project — and its
`parse_query` understands the same `from:`/`subject:`/`newer_than:Nd`
tokens Gmail's own search box uses, for familiarity, even though nothing
Gmail-specific remains in the codebase. Deliberately paired with a
dedicated, throwaway mailbox rather than the user's real inbox: an app
password isn't scoped per-protocol the way OAuth is — it authorizes SMTP
too, not just IMAP read access — so the blast radius of the credential
living on a deployed box is bounded by what's *in* that mailbox, not by
the credential's own scope.

**A source removed from `feeds.yaml` is filtered out, never deleted.**
`sources` DB rows are create-only — written once by `get_or_create_source`
the first time a source is ever refreshed — so nothing was removing a
row just because the source later disappeared from config, and the
sidebar kept showing it forever (found live, 2026-08-13: *"Uber
engineering still show in the left side bar"*). `list_sources()` now
takes an optional `valid_keys` set and filters to it; the API handler
passes the live config's keys. Its already-fetched articles are neither
deleted nor hidden from `All items`/`Starred` — only newly out-of-scope
*unread* ones get swept into `is_read=1` by `reconcile_read_state()`
(next entry), same as any other read article, fully reversible by
toggling read state back by hand.

**`reconcile_read_state()` runs on every `PUT /api/config`, marking
`is_read=1` — not hiding, not deleting.** When a source is removed or its
rules change, its previously-ingested articles don't retroactively
disappear on their own; without this they'd sit in `Unread` forever, no
longer relevant but never resolved. Considered and rejected: a new
`hidden` column (first implementation — real code, reverted) that would
have made these invisible in every view including `All items`/`Starred`,
requiring the app's first schema migration (`ALTER TABLE ... ADD COLUMN`,
non-trivial against DBs with real data on both the local machine and the
live VM). Live user feedback settled it: *"Why do you need migration? You
can just mark them as READ, right? That's existing feature."* — correct,
and simpler. The real tradeoff accepted by using plain `is_read` instead
of a dedicated flag: an article hidden this way is indistinguishable from
one the user genuinely read themselves, so there's no way to tell "was
filtered out, might be worth resurfacing if the rule loosens again" apart
from "actually read." Judged not worth a schema change to solve. Only
`is_read=0` rows are touched — already-read articles (by either path)
are left alone, so a genuinely-user-read article's `read_at` is never
overwritten.

**Editing a source locks `key`/`type`; deleting only ever touches
config, never the DB.** `PUT /api/sources/:id` accepts a request body
that could technically include `key`/`type`, and silently overwrites
whatever it sends for those two fields with the existing entry's actual
values — not a validation error, a deliberate no-op, because both are
identity: `_persist_entry`'s dedup is `(source_id, guid)` keyed off a
stable `key`, and changing it (or `type`, which determines which refresh
path a source even goes through) is really "delete this one, create a
different one," not an edit. `DELETE /api/sources/:id` reuses exactly the
behavior a raw-YAML removal already had before any UI existed for it —
`list_sources`' `valid_keys` filter hides it, `reconcile_read_state`
sweeps its still-unread articles to read — so the new button isn't a
second, more destructive way to remove a source than hand-editing the
file always was.

**`get_or_create_source()` only ever inserts — building the edit endpoint
surfaced a real, pre-existing gap.** Every refresh path calls it, but it
has no update branch: an existing row's `title`/`folder`/`url` columns
never change again once written, even when `feeds.yaml` does. Not new
behavior — refresh has always worked this way — but it meant a source
edited through the UI would validate, write to disk, and then not visibly
change in the sidebar, since nothing was ever going to refresh those
columns from config on its own. `update_source` (`sources.py`) writes
`title`/`folder`/`url` directly instead of assuming a future refresh will
reconcile them — it won't.

**Newsletter sources get a query *builder*, not a raw text field.** The
whole point of this tool is not asking the user to hand-write
`from:x subject:"y" newer_than:Nd` any more than they'd hand-edit YAML —
`SourceForm.tsx`'s `decomposeQuery()`/`composeQuery()` mirror
`connectors/imap.py`'s `parse_query()` regexes closely enough that an
existing source's query round-trips through the friendly from/subject/
window fields on edit, not just compose cleanly on create.

**Dependency minimalism.** Deliberately avoided FastAPI/pydantic
(Starlette + msgspec instead) and feedparser (stdlib
`defusedxml.ElementTree` + a ~150-line normalizer instead) — each swap
was chosen to keep the idle resident footprint small for a service meant
to run indefinitely on a personal machine. IMAP uses stdlib `imaplib`
directly, so newsletters need no client library at all, unlike the
now-removed Gmail OAuth path (`google-auth-oauthlib`).

## 6. Testing strategy

- **Unit, no network/subprocess**: every connector, the rules engine,
  dedup, date normalization, the readability extractor, the image proxy
  rewriter, and the `claude` CLI wrapper are tested via injected
  fetch/runner functions against fixtures. 192 tests as of this writing —
  see `docs/WORKLOG.md` for what each new round added.
- **Live verification for the pieces that can't be meaningfully faked**:
  real RSS feeds (including a CJK-language, hotlink-protected, non-UTF8
  one), real Chrome browser sessions (desktop + mobile viewport), and one
  real `claude` CLI generation run — which is what surfaced the
  `bypassPermissions` bug no unit test could have caught, since it's a
  property of the real CLI's headless permission handling.
- **No automated frontend test suite yet** (see PRD open questions) —
  frontend changes were verified via `tsc --noEmit`, `vite build`, and
  live browser testing per change.

## 7. Deployment / local operation

- Backend: `uv run uvicorn app.asgi:app --host 0.0.0.0 --port 8787` (LAN-
  reachable by default; `READER_CONFIG`/`READER_DB` env vars override
  paths).
- Frontend dev: `npm run dev` (Vite, also bound to `0.0.0.0`, proxies
  `/api` to `127.0.0.1:8787`). Production build (`npm run build`) is
  served directly by the backend via `StaticFiles` when `frontend/dist`
  exists.
- Newsletters: set `READER_IMAP_HOST`/`_USER`/`_PASSWORD` (an app
  password against a dedicated mailbox) — no setup script, no consent
  flow, nothing to re-run (see §5's `type: imap` entry).

### 7.1 Co-hosted VM deployment (`pengyaochen.com/reader/`)

Runs alongside an existing WordPress site on a single e2-micro (1 GB RAM).
Full history of the tradeoffs and what was found along the way is in
`docs/WORKLOG.md`, 2026-08-12; this is the resulting shape.

- **Path-prefixed, not subdomain.** Reuses the existing vhost/cert instead
  of provisioning a new one. `vite.config.ts`'s `base` is
  `VITE_BASE=/reader/` at build time; `frontend/src/api.ts` reads it back
  via `import.meta.env.BASE_URL` into an `API_BASE` constant prefixed onto
  every `fetch` call. Apache's `ProxyPass`/`ProxyPassReverse` strips the
  prefix before the request reaches uvicorn, so **the backend has zero
  `/reader/` awareness** — `content_html`'s baked-in `/api/img?url=...`
  (written once at ingest by `textutil.proxy_image_urls`) is rewritten to
  the prefixed path client-side, at render time, in
  `ArticleReader.tsx`'s `withApiBase` — the one `dangerouslySetInnerHTML`
  site — rather than server-side or via a DB migration.
- **Build artifacts pushed, not pulled.** `scripts/deploy.sh` runs
  entirely on the developer's machine: typecheck, `pytest`, `VITE_BASE=/reader/
  npm run build`, then the backend source + `frontend/dist` go up via
  `gcloud compute scp` and land via `cp` (not `rsync` — the VM's apt broke
  when Debian 10/buster was archived at EOL, so nothing gets installed to
  fix that). Vite never runs on the VM — the frontend is always built on
  the developer's laptop. Node itself *does* run on the VM as of
  2026-08-14 (installed from nodejs.org's prebuilt tarball, same
  apt-avoidance reasoning), but only to run the `claude` CLI as a
  subprocess of the backend, never to build anything. `git pull` isn't
  used either —
  deliberately: it wouldn't help with the build problem, and a laptop-side
  gate (tests fail → nothing ships) beats a VM that can end up mid-broken-
  state from a bad pull.
  `uv sync` on the VM resolves prebuilt `manylinux` wheels for
  `nh3`/`selectolax`/`msgspec`/`uvloop` — no Rust toolchain needed, which
  matters on a box this constrained.
- **`openreader` runs as a systemd `--user` unit**, not a system service —
  no root involvement in routine deploys/restarts. Needs
  `loginctl enable-linger openreader` once so the unit survives an SSH
  logout, and the sandboxing directives (`ProtectSystem=strict`,
  `MemoryMax=700M` — raised from `300M` on 2026-08-14, see below —
  `ProtectHome=read-only` with `/home/openreader/.claude` carved out via
  `ReadWritePaths` for the CLI's own OAuth token-refresh writes, etc.)
  that would normally need root to install are applied the same way a
  system unit would, at the cost of the credential file being owned by
  that user rather than root (a user manager can only read files it
  owns) — see §5's IMAP entry for why the credential in that file is
  scoped to a throwaway mailbox specifically because of this.
- **`llm.enabled: true`** as of 2026-08-14, for on-demand summarization —
  the only LLM feature this app has (topic-generation was removed the
  same day, see docs/WORKLOG.md). A single `claude -p` call peaks
  around ~300MB RSS, measured live — `MemoryMax` was raised from the
  original `300M` (sized only for the FastAPI process, and smaller than
  one call's own peak alone) to `700M` to accommodate it, verified via a
  `systemd-run --user --scope -p MemoryMax=700M` test that ran the real
  code path under the identical cgroup limit before trusting it. Still a
  tight fit on a 1GB box also running Apache/MySQL/PHP-FPM — workable only
  because usage is sparse/adhoc (personal, ~1 query/5min), not something
  to run at any real frequency. See docs/WORKLOG.md, 2026-08-14.
- **Identity: `READER_AUTH_MODE=optional`, `READER_ALLOWED_EMAILS` set**
  (`/opt/openreader/openreader.env`, see §5's trusted-header entry) — an
  anonymous visitor can reach every route, including `GET`s that render a
  public read-only browsing experience, but every write still 401s via
  `require_user_id`. `READER_READONLY_CONFIG` is correspondingly *not*
  set — not because "nothing unauthenticated can reach it" (that stopped
  being true the moment `optional` mode shipped; anonymous reads are the
  whole point), but because `PUT /api/config` specifically is
  `require_user_id`-gated regardless of mode, which is the narrower,
  actually-correct protection this flag would otherwise have provided at
  the whole-app level. History: briefly Apache Basic Auth (2026-08-13,
  same day as the original app-layer login) — dropped once its
  `WWW-Authenticate` popup turned out to be invisible to Chrome's
  password-manager save UI and its credential cache got evicted by mobile
  Chrome constantly enough to reprompt very frequently; Apache is a pure
  reverse proxy for `ProxyPass` purposes now, `mod_auth_openidc` config
  aside.
- Verified live end-to-end post-deploy: real RSS refresh (conditional-GET
  304s and dedup both confirmed against real feed servers, not just
  fixtures), the SSRF guard rejecting a loopback/metadata `/api/img` URL,
  and all four `type: imap` sources authenticating against a dedicated
  mailbox over real TLS.
