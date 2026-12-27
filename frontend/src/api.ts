// Typed fetch client for the reader backend. No abstraction beyond what's
// needed — TanStack Query owns caching, this owns the wire format.

// '/' locally and on LAN; '/reader/' when built for the VM's Apache
// ProxyPass mount (see vite.config.ts's `base`). import.meta.env.BASE_URL
// always has a trailing slash, so strip it once here rather than at every
// call site.
export const API_BASE = import.meta.env.BASE_URL.replace(/\/$/, '')

// mod_auth_openidc only handles `logout=` on its configured redirect URI,
// `/oidc/callback`. Putting the parameter on the protected `/reader/login`
// entry point does not clear an existing session: `Require valid-user`
// simply accepts the already-signed-in (possibly wrong) account and the
// request reaches Reader unchanged. Route through the callback to kill the
// gateway session, then return to the protected login path; that starts a
// fresh authorization request. The vhost adds `prompt=select_account`, so
// Google presents its account picker instead of silently choosing the same
// account again. See docs/WORKLOG.md, 2026-09-06.
const LOGIN_URL = `${API_BASE}/login`
export const SIGNIN_URL = `/oidc/callback?logout=${encodeURIComponent(LOGIN_URL)}`

export type ArticleOrigin = 'feed' | 'email'

/** One message of an article chat thread. `body` is plain text for the
 *  user's questions and server-sanitized HTML for answers. */
export interface ChatMessage {
  id: number
  role: 'user' | 'assistant'
  body: string
  created_at: string
}

export interface ChatThread {
  messages: ChatMessage[]
  pending: string | null
  pending_html?: string
  pending_status?: string | null
  failed?: { question: string; answer_html: string; error: string } | null
}

/** React Query key for one article's chat thread. */
export const chatQueryKey = (articleId: number) => ['chat', articleId] as const

export const questionsQueryKey = ['questions'] as const

export interface QuestionArticle {
  article_id: number
  title: string
  question_count: number
  last_asked_at: string
  preview: string
  latest_question_id: number
}

export interface Article {
  id: number
  source_id: number
  guid: string
  url: string
  canonical_url: string | null
  title: string
  author: string
  published_at: string | null
  fetched_at: string | null
  excerpt: string
  content_html: string
  top_image_path: string | null
  // When the full-text fetch succeeded / last failed. A later success leaves
  // hydrate_failed_at set, so check hydrated_at first.
  hydrated_at: string | null
  hydrate_failed_at: string | null
  matched_rule: string | null
  origin: ArticleOrigin
  is_read: boolean
  read_at: string | null
  is_starred: boolean
  llm_summary_html: string | null
  llm_summary_at: string | null
  source_title?: string
}

// Shape of a row from GET /api/articles — deliberately missing
// content_html/llm_summary_html (see app/store.py's _LIST_COLUMNS): the
// list view never renders either field, and shipping them made a 50-item
// page ~570KB of JSON the client immediately discarded. `has_summary`
// stands in for llm_summary_html so the list can still show a summary
// indicator without the body. GET /api/articles/:id (`api.article`) still
// returns the full Article.
export type ArticleListItem = Omit<Article, 'content_html' | 'llm_summary_html'> & {
  has_summary: boolean
}

export type SourceType = 'rss' | 'imap' | 'web'

export interface Source {
  id: number
  key: string
  type: SourceType
  title: string
  folder: string
  last_fetched_at: string | null
  last_error: string | null
  unread_count: number
}

// Full detail for one source — GET /api/sources/:id. Adds the
// config-derived fields (url/query/etc.) the lean sidebar listing above
// doesn't carry; used to pre-fill the edit form.
export interface SourceDetail extends Source {
  url: string | null
  query: string | null
  mailbox_folder: string | null
  item_selector: string | null
  fetch_full_text: boolean
  rules: Rule[]
}

export interface RefreshSourceReport {
  key: string
  status: 'ok' | 'not_modified' | 'error'
  fetched?: number
  new?: number
  filtered?: number
  error?: string
}

export interface RefreshReport {
  elapsed_ms: number
  sources: RefreshSourceReport[]
}

export type RuleAction = 'include' | 'exclude'
export type RuleField = 'title' | 'summary' | 'content' | 'author' | 'url' | 'any'

export interface Rule {
  action: RuleAction
  field: RuleField
  pattern: string
}

// Two source shapes the add/edit form can submit — url only makes sense
// for rss, query/mailbox_folder only for imap. `key` is only present when
// creating (POST); the backend locks key/type on edit (PUT) regardless of
// what's sent, so update payloads omit it rather than imply it's editable.
interface SourceFieldsRss {
  type: 'rss'
  title: string
  folder: string
  url: string
  fetch_full_text?: boolean
  rules?: Rule[]
}

interface SourceFieldsImap {
  type: 'imap'
  title: string
  folder: string
  query?: string
  mailbox_folder?: string
  rules?: Rule[]
}

// A scraped web page (the web feed builder) — item_selector is the CSS
// selector the preview picked or the user typed; see connectors/webpage.py.
interface SourceFieldsWeb {
  type: 'web'
  title: string
  folder: string
  url: string
  item_selector: string
  fetch_full_text?: boolean
  rules?: Rule[]
}

export type SourceFields = SourceFieldsRss | SourceFieldsImap | SourceFieldsWeb
export type NewSource = SourceFields & { key: string }

// POST /api/webfeed/preview — what a web-page source built from `url`
// would ingest. `candidates` are best-first; a `custom` one (the user's
// own selector) always comes first when a selector was sent. `feed_links`
// are RSS/Atom feeds the page advertises (or the URL itself, if it is one).
export interface WebFeedItem {
  title: string
  url: string
  published_at: string | null
  summary: string
}

export interface WebFeedCandidate {
  selector: string
  custom: boolean
  label?: string | null
  count: number
  items: WebFeedItem[]
}

export interface WebFeedPreview {
  final_url: string
  page_title: string
  feed_links: string[]
  candidates: WebFeedCandidate[]
}

// The signed-in account, or the anonymous state (id/username both null)
// under `optional` mode — see docs/WORKLOG.md, 2026-09-05. `auth_enabled`
// is false on a no-login deployment (`off` mode, local/LAN), where a
// non-null id is the default account rather than anyone who signed in.
export interface Me {
  id: number | null
  username: string | null
  auth_enabled: boolean
}

// Thrown instead of a generic Error on a 401, so callers (App.tsx's
// top-level auth check) can tell "not authenticated" apart from a normal
// request failure. Only reachable in `required` mode now — `optional`
// mode (this deployment's default) lets reads through anonymously; see
// docs/WORKLOG.md, 2026-09-05.
export class UnauthorizedError extends Error {}
export class ConflictError extends Error {}

// Thrown on a 403 — the caller completed Google sign-in (Apache accepts
// any Google account; it doesn't know about READER_ALLOWED_EMAILS), but
// the email isn't on this app's own allowlist. `email` is the backend's
// echo of the caller's own identity (pchauth's starlette_adapter,
// 2026-09-07), letting App.tsx show "signed in as X, not authorized"
// instead of silently looking identical to never having signed in at all.
export class ForbiddenError extends Error {
  email: string | null
  constructor(message: string, email: string | null) {
    super(message)
    this.email = email
  }
}

// Every call goes through here. `credentials: 'include'` is a no-op under
// trusted_header (there's no cookie of this app's own any more — identity
// comes from Apache's X-Remote-Email header), kept only in case a
// deployment ever sits behind something that does use cookies.
function apiFetch(path: string, init?: RequestInit): Promise<Response> {
  return fetch(`${API_BASE}${path}`, { ...init, credentials: 'include' })
}

async function json<T>(res: Response): Promise<T> {
  if (!res.ok) {
    if (res.status === 401) throw new UnauthorizedError('not authenticated')
    let detail = res.statusText
    let email: string | null = null
    try {
      const body = await res.json()
      detail = body.error ?? detail
      email = body.email ?? null
    } catch {
      /* ignore */
    }
    if (res.status === 403) throw new ForbiddenError(detail, email)
    if (res.status === 409) throw new ConflictError(detail)
    throw new Error(detail)
  }
  return res.json()
}

export interface SummaryProgress {
  html: string
  pending: boolean
  error: string | null
}
export const summaryProgressKey = (id: number) => ['summary-progress', id] as const

async function readGeneration<T>(
  res: Response, field: 'summary_html' | 'answer_html', onProgress: (html: string) => void,
  interrupted: string, onStatus?: (status: string | null) => void,
): Promise<T> {
  if (!res.ok || !res.headers.get('content-type')?.includes('text/event-stream')) {
    return json<T>(res)
  }
  if (!res.body) throw new Error(interrupted)
  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  try {
    while (true) {
      const { value, done } = await reader.read()
      buffer += decoder.decode(value, { stream: !done })
      let end: number
      while ((end = buffer.indexOf('\n\n')) >= 0) {
        const frame = buffer.slice(0, end)
        buffer = buffer.slice(end + 2)
        const data = frame.split('\n').filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n')
        if (!data) continue
        const event = JSON.parse(data)
        if (event.type === 'error') throw new Error(event.error)
        if (event.type === 'progress') {
          if (typeof event[field] === 'string') onProgress(event[field])
          if ('status' in event && onStatus) onStatus(typeof event.status === 'string' ? event.status : null)
        }
        if (event.type === 'done') return event as T
      }
      if (done) throw new Error(interrupted)
    }
  } finally {
    await reader.cancel().catch(() => {})
    reader.releaseLock()
  }
}

async function streamSummary(id: number, onProgress: (html: string) => void) {
  const res = await apiFetch(`/api/articles/${id}/summarize`, {
    method: 'POST', headers: { Accept: 'text/event-stream' },
  })
  return readGeneration<{ summary_html: string; llm_summary_at: string }>(
    res, 'summary_html', onProgress, 'Connection interrupted. Reconnect to finish the summary.',
  )
}

async function streamChat(
  id: number, question: string, onProgress: (html: string) => void, onStatus?: (status: string | null) => void,
) {
  const res = await apiFetch(`/api/articles/${id}/chat`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
    body: JSON.stringify({ question }),
  })
  return readGeneration<{ messages: ChatMessage[] }>(
    res, 'answer_html', onProgress, 'Connection interrupted while answering.', onStatus,
  )
}

export const api = {
  // There is no login/logout call any more — signing in means visiting
  // any gated pengyaochen.com path and letting Apache's Google redirect
  // run; signing out is the shared gateway's logout, not this app's.
  me: () => apiFetch('/api/me').then((r) => json<Me>(r)),

  sources: () => apiFetch('/api/sources').then((r) => json<Source[]>(r)),

  questionArticles: (query: string, before: number | null, limit: number) => {
    return apiFetch('/api/questions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ q: query, before, limit }),
    }).then((r) => json<QuestionArticle[]>(r))
  },

  articles: (params: {
    view?: string
    source_id?: number
    folder?: string
    offset?: number
    limit?: number
  }) => {
    const qs = new URLSearchParams()
    if (params.view) qs.set('view', params.view)
    if (params.source_id) qs.set('source_id', String(params.source_id))
    if (params.folder) qs.set('folder', params.folder)
    if (params.offset) qs.set('offset', String(params.offset))
    if (params.limit) qs.set('limit', String(params.limit))
    return apiFetch(`/api/articles?${qs}`).then((r) => json<ArticleListItem[]>(r))
  },

  article: (id: number) => apiFetch(`/api/articles/${id}`).then((r) => json<Article>(r)),

  markRead: (id: number) =>
    apiFetch(`/api/articles/${id}/read`, { method: 'POST' }).then((r) => json<{ ok: boolean }>(r)),

  toggleStar: (id: number) =>
    apiFetch(`/api/articles/${id}/star`, { method: 'POST' }).then((r) =>
      json<{ is_starred: boolean }>(r),
    ),

  summarize: streamSummary,

  /** `pending` is the question still being answered on the server, if any. */
  getChat: (id: number) =>
    apiFetch(`/api/articles/${id}/chat`).then((r) => json<ChatThread>(r)),

  sendChat: streamChat,

  toggleRead: (id: number) =>
    apiFetch(`/api/articles/${id}/toggle-read`, { method: 'POST' }).then((r) =>
      json<{ is_read: boolean }>(r),
    ),

  refresh: (sourceKey?: string) =>
    apiFetch(
      `/api/refresh${sourceKey ? `?source=${encodeURIComponent(sourceKey)}` : ''}`,
      { method: 'POST' },
    ).then((r) => json<RefreshReport>(r)),

  addSource: (source: NewSource) =>
    apiFetch('/api/sources', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(source),
    }).then((r) => json<{ ok: boolean; key: string }>(r)),

  previewWebFeed: (url: string, selector?: string) =>
    apiFetch('/api/webfeed/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url, selector: selector || undefined }),
    }).then((r) => json<WebFeedPreview>(r)),

  getSource: (id: number) => apiFetch(`/api/sources/${id}`).then((r) => json<SourceDetail>(r)),

  updateSource: (id: number, fields: SourceFields) =>
    apiFetch(`/api/sources/${id}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(fields),
    }).then((r) => json<{ ok: boolean; key: string; reconciled: number }>(r)),

  removeSource: (id: number) =>
    apiFetch(`/api/sources/${id}`, { method: 'DELETE' }).then((r) =>
      json<{ ok: boolean; reconciled: number }>(r),
    ),

  markAllRead: (sourceId: number) =>
    apiFetch(`/api/sources/${sourceId}/mark-all-read`, { method: 'POST' }).then((r) =>
      json<{ ok: boolean; marked: number }>(r),
    ),

  markAllUnreadRead: () =>
    apiFetch('/api/articles/mark-all-read', { method: 'POST' }).then((r) =>
      json<{ ok: boolean; marked: number }>(r),
    ),

  llmStatus: () => apiFetch('/api/llm-status').then((r) => json<{ enabled: boolean; web_search?: boolean }>(r)),

  getConfig: () => apiFetch('/api/config').then((r) => json<{ yaml: string }>(r)),

  putConfig: (yaml: string) =>
    apiFetch('/api/config', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ yaml }),
    }).then((r) => json<{ ok: boolean }>(r)),
}
