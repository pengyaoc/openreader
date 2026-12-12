# OpenReader

**The open-source, self-hosted alternative to Feedly and Inoreader —
without the monthly bill.**

Feedly and Inoreader charge you every month for things that are just
config on your own server: regex filtering, folders, full-text
extraction, newsletter ingestion, AI summaries. OpenReader gives you all
of that for free, running on hardware you control, with your data in a
SQLite file you own — not a third party's database. It's small enough to
run on a **sub-1GB RAM VM** (it was built and is run daily on a $5/month
1GB instance, sharing that box with a full WordPress install), so
self-hosting it doesn't mean paying for a bigger server than the
subscription you're replacing.

- **No monthly fee.** Deterministic RSS/Atom filtering, IMAP newsletter
  ingestion, full-text extraction, and a fast keyboard-driven reader —
  the features other readers put behind a paywall — are just yours.
- **AI summaries without the SaaS markup.** Feedly AI and Inoreader
  Intelligence resell LLM summaries at a premium. OpenReader's Summarize
  button runs on *your own* Claude subscription — same capability,
  no markup, and the summary is faithful to the article's own text only
  (no outside knowledge, no speculation).
- **Your data never leaves your server.** No analytics, no tracking, no
  third party ever sees your reading list or your mailbox. It's a SQLite
  file on disk that you control end to end.
- **Built for you and the people you live with.** Not a stripped-down
  multi-tenant SaaS product — a fast reader with no job queue, no
  "upgrade to unlock this" screens. Feeds refresh every 12 hours and on
  the Refresh button. Summarize is a button. Nothing else runs unless you
  ask it to. Add
  as many accounts as you like: each gets its own read and starred state
  over one shared feed list, and nobody is billed per seat.
- **Cheap to run.** Small enough to co-host with something else on the
  smallest VM your cloud provider sells.

## Features

- **RSS & Atom feeds** — add any feed by URL. Standard-compliant parsing
  (RSS 2.0, Atom, RDF) via `defusedxml`, conditional `GET` (ETag/
  Last-Modified) so a routine refresh costs almost nothing against
  well-behaved servers.
- **Email newsletters (IMAP)** — reads a mailbox with an app password, no
  OAuth, no re-auth or token-expiry maintenance, read-only throughout
  (SEARCH/FETCH only, mailbox opened `readonly=True` — never
  STORE/EXPUNGE/DELETE). Sources sharing a mailbox folder are batched
  into one `SEARCH`/`FETCH` pass, not one per newsletter.
- **Content filtering** — per-source regex `include`/`exclude` rules,
  matched against title/summary/content/author/url. `exclude` always
  wins; `include` (when present) requires at least one match to let an
  item through. Every kept article stores *which* rule let it in, so
  filtering is auditable, not a black box.
- **Full article mode** — many feeds only publish a truncated
  summary/teaser in the feed itself. Opening one of those fetches and
  extracts the full page a single time and caches it forever, instead of
  leaving you stuck reading a "click here to continue" stub. Lazy and
  per-article — bandwidth is spent only on what you actually open, not a
  background sweep of the whole feed.
- **Content summarization** — a Summarize button in the reader, next to
  Star. Faithful to the article's own text only (no outside knowledge, no
  speculation), proportional length, formatted with bullets and bold
  highlighting. Runs on your Claude subscription (not API billing), only
  on manual trigger, generated once and cached forever per article.
- **Article chat** — a 💬 button in the reader (or `c`) opens a chat about
  the open article: a side panel on desktop, a bottom sheet on phones.
  Shares a Summary/Chat sidebar with progressively streamed AI summaries,
  keeping the article visible on desktop. Multi-turn, one conversation per article per account, and it's still
  there when you come back. Answers come from the article first; anything
  from general knowledge is marked "Beyond the article". Same Claude CLI
  and subscription as Summarize; the CLI keeps the conversation, and only
  one Claude call runs at a time so it fits a small VM.
- **One timer, nothing else.** Feeds refresh on their own every 12 hours
  (`auto_refresh_hours` in `feeds.yaml`; `0` turns it off), counted from
  the last full refresh, so pressing Refresh resets the clock. Summarize
  and chat are buttons and never run on their own.
- Dark/light themes, responsive down to phone width, images proxied
  server-side (sidesteps hotlink protection and keeps your IP off
  third-party image hosts).

## Screenshots

| Article list | Fullscreen reader |
|---|---|
| ![Article list view, showing the sidebar with RSS/newsletter sources grouped into folders, unread counts, and the main list of articles](https://raw.githubusercontent.com/pengyaoc/openreader/main/docs/screenshots/article-list.png) | ![Fullscreen article reader view, showing the article title, byline, prev/next navigation, and Summarize/Star controls in the top bar](https://raw.githubusercontent.com/pengyaoc/openreader/main/docs/screenshots/article-reader.png) |

See [`docs/PRD.md`](docs/PRD.md) for the full product spec and
[`docs/ERD.md`](docs/ERD.md) for architecture, the database schema, and
the non-obvious technical decisions (and why). [`docs/WORKLOG.md`](docs/WORKLOG.md)
is a running log of what changed and why, including real bugs found along
the way.

## Self-hosting

### 1. Run it locally

Requires Python 3.13+, [`uv`](https://docs.astral.sh/uv/), and Node 18+.

```bash
# Backend
cd backend
uv sync
cp ../config/feeds.example.yaml ../config/feeds.yaml   # edit to taste
uv run uvicorn app.asgi:app --host 0.0.0.0 --port 8787

# Frontend (separate terminal)
cd frontend
npm install
npm run dev
```

Open `http://localhost:5173`. The Vite dev server proxies `/api` to the
backend on port 8787. Both bind to `0.0.0.0` by default, so the app is
also reachable from other devices on your LAN (e.g. `http://<your-ip>:5173`
from a phone).

For a production-style run — one port, no separate Vite dev server, the
way you'd access it from your phone over LAN — build the frontend and let
the backend serve it directly:

```bash
./scripts/serve.sh
```

This always rebuilds `frontend/dist` before starting the backend. Run it
this way (not the two-terminal dev setup above) any time you want
`:8787`/your LAN URL to reflect the latest frontend changes — `frontend/dist`
is a static build snapshot, so the backend will silently keep serving
whatever was last built otherwise. (Equivalent to running `cd frontend &&
npm run build` then `cd ../backend && uv run uvicorn app.asgi:app --host
0.0.0.0 --port 8787` by hand, in order, every time.)

### 2. Add your sources

`config/feeds.yaml` is the source of truth for sources and filter rules —
copy it from `config/feeds.example.yaml` (it's gitignored: it's your
personal reading list, not something to commit). Edit it by hand, or from
inside the app (the "Add source" form, or the raw YAML editor — both
validate before writing and never leave a broken file on disk).

Environment variables (all optional, sensible defaults):

| Variable | Default |
|---|---|
| `READER_CONFIG` | `config/feeds.yaml` |
| `READER_DB` | `data/reader.db` |
| `READER_MEDIA` | `data/media` |
| `READER_IMAP_HOST` / `_USER` / `_PASSWORD` | unset — required together for `type: imap` sources |
| `READER_READONLY_CONFIG` | unset — set to `1` to make `PUT /api/config` return 403 |
| `READER_SESSION_SECRET` | unset — no login required (see step 4); setting it is what turns login on |
| `READER_AUTH_PASSWORD_HASH` | unset — bcrypt hash seeding the *first* account on a brand-new DB only (see step 4) |
| `READER_TAVILY_API_KEY` | unset — optional Tavily API key enabling open-internet search inside article chat (also accepts `TAVILY_API_KEY`) |

### 3. (optional) Newsletters via IMAP

Pulls newsletters straight from a mailbox as sources, read-only throughout
(SEARCH/FETCH only, opened with `readonly=True` — never STORE/EXPUNGE/DELETE).
Authenticates with an app password rather than OAuth: no consent screen, no
token to refresh, nothing that expires and needs re-auth.

1. **Get an app password** for the mailbox you want to read from (for a
   Gmail account: [Google Account → Security → App
   passwords](https://myaccount.google.com/apppasswords) — requires 2-Step
   Verification to be enabled). A dedicated newsletter-only mailbox is
   worth setting up separately from your primary inbox, so this app only
   ever sees what you've deliberately routed to it.
2. **Set the three IMAP environment variables** before starting the
   backend: `READER_IMAP_HOST` (e.g. `imap.gmail.com`), `READER_IMAP_USER`,
   `READER_IMAP_PASSWORD` (the app password, not your account password).
   All three are required together — a partial set is treated as "IMAP not
   configured".
3. **Add a `type: imap` source** to `feeds.yaml`, with a Gmail-search-style
   `query` (`from:`/`subject:`/`newer_than:` — IMAP SEARCH doesn't support
   Gmail's full operator set, so only those three tokens are understood):
   ```yaml
   - key: some-newsletter
     type: imap
     title: Some Newsletter
     folder: Newsletters
     query: "from:sender@example.com newer_than:30d"
   ```
   `newer_than:N` in the query keeps the first refresh from backfilling
   years of mailbox history. `mailbox_folder` (optional, defaults to
   `INBOX`) picks which folder to SEARCH if your mail client filters
   newsletters into their own folder. Press **Refresh feeds** in the app
   (or `POST /api/refresh`) to pull now. The app also refreshes every
   source by itself every 12 hours (`auto_refresh_hours`).

   All IMAP sources in one refresh share a single connection, opened once
   and reused sequentially rather than one connection per source — mail
   providers can silently throttle a datacenter IP that opens many fresh
   logins in quick succession. Sources that share a `mailbox_folder` also
   share a single `SEARCH`/`FETCH` pass rather than one each: each message
   is fetched once and then matched locally against every source sharing
   its folder (your `from:`/`subject:` query tokens, then the regex
   rules), so N newsletters in one folder cost one round-trip, not N. A
   newly-added source backfills up to 7 days of history on its first sync
   regardless of what its own `query` requests — a deliberate cap so one
   wide-window source sharing a folder with already-synced ones can't
   force a much larger re-scan on every routine refresh.

### 4. (optional) Login, for public access

Off by default — same as everything else on this page, local/LAN use has
never required a password. Set this up if the app is reachable from the
internet (see the co-hosted VM deployment in `docs/ERD.md` §7.1), which is
the only scenario it exists for.

The app has its own login screen and a 90-day session cookie — no
Apache/reverse-proxy config needed, and unlike Basic Auth (this app's
approach until 2026-08-13), Chrome recognizes the real `<form>` login and
offers to save credentials, and the session doesn't get dropped every
time a mobile browser reclaims a backgrounded tab.

Accounts are rows in the DB's `users` table, each with its own read and
starred state (see **Accounts** below). Feeds are shared: one
`config/feeds.yaml`, one copy of every article, one set of summaries.

1. **Generate a session secret, locally, and set it:**
   ```bash
   python3 -c "import secrets; print(secrets.token_hex(32))"
   ```
   `READER_SESSION_SECRET` is the single switch: set, a login is required
   and it signs the session cookie; unset, no login is required and every
   request is served as the first account. Nothing else turns auth on or
   off — in particular `READER_AUTH_PASSWORD_HASH` does not, because it's
   consumed once at first-run and then dead, so removing the stale line
   must not silently unlock the deployment.
2. **Create your accounts** with the admin CLI (see **Accounts** below).
   On a brand-new DB, `READER_AUTH_PASSWORD_HASH` — a bcrypt hash from
   `htpasswd -nbB reader 'your-password'`, hash portion only — seeds the
   password of the one auto-created account, saving a step. It's ignored
   on every startup after that; the password of record lives in the DB.

### Accounts

Managed entirely from the CLI — there's no signup page and no
change-password endpoint. Run from `backend/` (or `/opt/openreader/backend`
on the VM):

```bash
uv run python -m app.useradm list                     # accounts + their read/starred counts
uv run python -m app.useradm add <username>           # prompts for a password
uv run python -m app.useradm set-password <username>
uv run python -m app.useradm rename <old> <new>
uv run python -m app.useradm copy-password <from> <to>   # two people, one shared password
```

`add` and `set-password` also take `--hash '$2b$...'` if you already have
a bcrypt hash. Every startup guarantees at least one account exists
(created as `reader` if the table is empty), so `rename` is usually the
first thing you run.

Notes:
- **Account 1 is special** in exactly two ways: pre-multi-user read state
  was migrated onto it, and it's the identity used when no login is
  configured. Otherwise accounts are peers.
- **Changing a password doesn't end existing sessions.** The cookie
  carries only an account id and an expiry. To invalidate every session
  everywhere, rotate `READER_SESSION_SECRET`.
- **There's no `delete-user`.** Deleting an account cascades away its
  entire read/starred history, which shouldn't be one flag away.

### 5. (optional) Article summarization & web-enabled chat

Off by default (`llm.enabled: false` — a hard kill switch: the UI and API
endpoint are hidden/404 and `claude` is never invoked while it's off).
To use it, you need the [`claude`](https://claude.com/product/claude-code)
CLI installed and logged into your Claude subscription (not API billing —
this is the whole point: no per-summary markup). Flip `llm.enabled: true`
in `feeds.yaml`, then press **Summarize** or **Chat** on any open article.

To let article chat search the open internet automatically when a question
needs up-to-date or external context, set `READER_TAVILY_API_KEY` (e.g. in
`/opt/openreader/openreader.env` on the VM). Chat then exposes a single
read-only Tavily `web_search` tool to Claude via MCP; web-sourced context is
still separated under **Beyond the article** with clickable source links.
Summaries stay strictly grounded in the article text and never use web search.

### 6. Deploy to a small VM

`scripts/deploy.sh` (typecheck + test + build + push to the VM + restart
the service) has no real identifiers hardcoded in it — it sources
`scripts/deploy.env` (gitignored) for your GCP zone/project, VM name, and
the public URL to verify against after deploying:

```bash
cp scripts/deploy.env.example scripts/deploy.env   # then edit it
```

If you're running this as a long-lived `systemd --user` service — see
`docs/ERD.md` §7.1 for the full co-hosted-VM writeup this is drawn from,
including exactly how it coexists with WordPress on a single 1GB
instance — put **every** environment variable the service needs, secret
and non-secret alike, in one file loaded via systemd's `EnvironmentFile=`
directive, rather than splitting secrets into that file and non-secrets
into inline `Environment=` lines in the unit itself. One file is easier to
audit, back up, and reason about than config split across two.

`EnvironmentFile=` is a systemd directive that loads `KEY=value` lines
from a plain file at service start — distinct from `Environment=`, which
sets a var inline in the unit file. A leading `-` before the path (as
below) means "don't error if the file is missing."

1. **Create the env file** (owned by the service user, not world-readable
   — this holds real secrets):
   ```bash
   sudo -u <service-user> tee /opt/openreader/openreader.env > /dev/null << 'EOF'
   # Secrets
   READER_IMAP_HOST=imap.gmail.com
   READER_IMAP_USER=your-newsletter-inbox@example.com
   READER_IMAP_PASSWORD=your-app-password
   READER_SESSION_SECRET=...                # from `secrets.token_hex(32)`, see step 4
   READER_AUTH_PASSWORD_HASH=$2b$...        # first-run seed only, see step 4
   READER_TAVILY_API_KEY=tvly-...           # optional: enables web search in article chat

   # Non-secret process wiring — kept in the same file so there's exactly
   # one place to look, not because it's sensitive
   READER_CONFIG=/opt/openreader/config/feeds.yaml
   READER_DB=/opt/openreader/data/reader.db
   READER_MEDIA=/opt/openreader/data/media
   PATH=/opt/node/bin:/home/<service-user>/.npm-global/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
   EOF
   chmod 600 /opt/openreader/openreader.env
   ```
   The `PATH` override is only needed if you're using article
   summarization — it's what lets the service find the `claude` CLI
   (installed under `/opt/node` + a user-local npm prefix, since `apt` is
   often unusable on an old/frozen distro — see `docs/WORKLOG.md`,
   2026-08-14, for why and how) as a subprocess. Drop it if you're not
   using that feature.

2. **Point the systemd unit at just that one file** — no inline
   `Environment=` lines at all:
   ```ini
   [Unit]
   Description=OpenReader (self-hosted feed reader)
   After=network.target

   [Service]
   WorkingDirectory=/opt/openreader/backend
   # A Unix socket, not a TCP port: Apache sets X-Remote-Email and the app
   # trusts it, so nothing but Apache may reach the app. Create the folder
   # once as root: install -d -o <service-user> -g www-data -m 0710 \
   #   /var/lib/openreader-sock   (other local accounts can't get in), and
   # proxy with: ProxyPass unix:/var/lib/openreader-sock/reader.sock|http://localhost/
   ExecStart=%h/.local/bin/uv run uvicorn app.asgi:app --uds /var/lib/openreader-sock/reader.sock
   Restart=on-failure
   RestartSec=5

   EnvironmentFile=-/opt/openreader/openreader.env

   # Sandboxing (optional but recommended)
   NoNewPrivileges=true
   UMask=0077          # data files readable by the service account only
   PrivateTmp=true
   ProtectSystem=strict
   ProtectHome=read-only
   # Carve out exactly what needs to be writable: app data/config, plus
   # ~/.claude if you're using article summarization (the `claude` CLI
   # needs to write there for its own OAuth token refresh).
   ReadWritePaths=/opt/openreader/data /opt/openreader/config /home/<service-user>/.claude /var/lib/openreader-sock
   # Size well past a single `claude -p` call's own peak RSS (~300MB,
   # measured live) if using summarization, not just the FastAPI process's
   # own baseline — see docs/WORKLOG.md, 2026-08-14, for how this was
   # measured and why 300M OOM-killed the first real call.
   MemoryMax=700M

   [Install]
   WantedBy=default.target
   ```

3. **Reload and restart** after either file changes:
   ```bash
   systemctl --user daemon-reload
   systemctl --user restart openreader
   ```

`config/feeds.yaml` stays separate from this file on purpose — it's your
live source list, edited far more often than secrets, and already covered
in step 2 above.

## Development

```bash
cd backend && uv run pytest -q      # 247+ tests, no network/subprocess
cd frontend && npx tsc --noEmit -p tsconfig.app.json && npm run build
```

Backend tests are unit tests against injected fetch/subprocess functions
— nothing touches the network or spawns a real process. Frontend changes
are verified via typecheck + build + live browser testing (no automated
frontend test suite yet).

## Project structure

```
backend/app/
├── connectors/    # RSS/Atom/RDF parser, IMAP client, date normalization
├── ingest/        # regex rules engine, dedup, lazy full-text extraction,
│                  # sanitize, the synchronous refresh loop (incl. IMAP's
│                  # shared per-folder SEARCH/FETCH batching)
├── summarize.py   # claude CLI wrapper for on-demand article summarization
├── useradm.py     # account admin CLI (`python -m app.useradm`)
└── api/           # Starlette route handlers
frontend/src/
├── components/    # Sidebar, ArticleList, ArticleReader, ConfigEditor, ...
└── App.tsx         # 3-pane shell + state
docs/
├── PRD.md          # product requirements
├── ERD.md           # architecture + entity-relationship diagram
└── WORKLOG.md        # chronological change log
```

## License

[MIT](LICENSE).
