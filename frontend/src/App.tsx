import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
} from '@tanstack/react-query'
import {
  api,
  summaryProgressKey,
  type SummaryProgress,
  ForbiddenError,
  SIGNIN_URL,
  UnauthorizedError,
  type Article,
  type ArticleListItem,
  type Source,
} from './api'
import type { ViewSelection } from './types'
import { Sidebar } from './components/Sidebar'
import { ArticleList, QuestionsList } from './components/ArticleList'
import { ArticleReader } from './components/ArticleReader'
import { SettingsDrawer } from './components/SettingsDrawer'
import { Icon } from './components/Icon'

const VIEW_TITLES: Record<string, string> = {
  all: 'All items',
  unread: 'Unread',
  starred: 'Starred',
}

// Matches the backend's default page size (app/api/articles.py) — the
// article list is paginated, loaded a page at a time via "Load more"
// rather than the old behavior of silently capping at the server default
// with no way to see anything past it.
const ARTICLES_PAGE_SIZE = 50
// The backend's cap on ?limit (app/api/articles.py's list_articles).
const ARTICLES_MAX_LIMIT = 200

type ArticleListParams = { view: string; source_id?: number; folder?: string }

// After a refresh or a settings save. A plain invalidateQueries refetched an
// infinite list one page after another: 5 loaded pages meant 5 sequential
// requests before the list settled. The list on screen instead reloads its
// loaded pages (up to the backend's limit) in one request, split back into
// pages, so it keeps its length and scroll position. Lists not on screen
// keep only their first page and refetch that when next shown.
async function refetchArticleLists(qc: QueryClient) {
  const queries = qc.getQueryCache().findAll({ queryKey: ['articles'] })
  await Promise.all(
    queries.map(async (query) => {
      const data = query.state.data as ArticlesPages | undefined
      const trimAndInvalidate = () => {
        if (data) {
          qc.setQueryData<ArticlesPages>(query.queryKey, {
            pages: data.pages.slice(0, 1),
            pageParams: data.pageParams.slice(0, 1),
          })
        }
        return qc.invalidateQueries({ queryKey: query.queryKey, exact: true })
      }
      if (!data || data.pages.length <= 1 || !query.isActive()) return trimAndInvalidate()

      const pageCount = Math.min(data.pages.length, ARTICLES_MAX_LIMIT / ARTICLES_PAGE_SIZE)
      const params = query.queryKey[1] as ArticleListParams
      let rows: ArticleListItem[]
      try {
        rows = await api.articles({ ...params, limit: pageCount * ARTICLES_PAGE_SIZE })
      } catch {
        return trimAndInvalidate()
      }
      const pages: ArticleListItem[][] = []
      for (let i = 0; i < rows.length; i += ARTICLES_PAGE_SIZE) {
        pages.push(rows.slice(i, i + ARTICLES_PAGE_SIZE))
      }
      if (pages.length === 0) pages.push([])
      qc.setQueryData<ArticlesPages>(query.queryKey, {
        pages,
        pageParams: pages.map((_, i) => i * ARTICLES_PAGE_SIZE),
      })
    }),
  )
}

type ArticlesPages = { pages: ArticleListItem[][]; pageParams: number[] }

// Article detail fields the list cache doesn't carry (see api.ts's
// ArticleListItem) — dropped from a list-cache patch, with llm_summary_html
// collapsed to the has_summary flag the list *does* carry.
function toListPatch(patch: Partial<Article>): Partial<ArticleListItem> {
  const { content_html: _content_html, llm_summary_html, ...rest } = patch
  const listPatch: Partial<ArticleListItem> = rest
  if (llm_summary_html !== undefined) listPatch.has_summary = llm_summary_html !== null
  return listPatch
}

// Patch cached article data in place rather than invalidating — marking an
// article read should grey it out where it sits, not yank it out of the
// "Unread" list or refetch/reflow the whole page underneath the reader.
function patchArticleCaches(qc: QueryClient, id: number, patch: Partial<Article>) {
  const listPatch = toListPatch(patch)
  qc.setQueriesData<ArticlesPages>({ queryKey: ['articles'] }, (old) =>
    old && {
      ...old,
      pages: old.pages.map((page) => page.map((a) => (a.id === id ? { ...a, ...listPatch } : a))),
    },
  )
  qc.setQueryData<Article>(['article', id], (prev) => (prev ? { ...prev, ...patch } : prev))
}

function hasSettledBody(article: Article): boolean {
  return article.hydrated_at != null || (!!article.content_html && article.hydrate_failed_at == null)
}

// Shared by the open-article query and the neighbor prefetch below, so a
// prefetched article lands under exactly the key and cache policy the
// reader will look it up with. An article body never changes after
// hydration (read/star mutations patch the cache in place — see
// patchArticleCaches), so once it's there, there's no reason to refetch it
// just from time passing. A body that is missing, or whose full-text fetch
// failed, can still arrive: the server retries it, partly when this GET asks
// for it. So that response is always stale, and reopening refetches it.
function articleQueryOptions(id: number) {
  return {
    queryKey: ['article', id],
    queryFn: () => api.article(id),
    staleTime: (query: { state: { data?: Article } }) =>
      query.state.data && !hasSettledBody(query.state.data) ? 0 : Infinity,
    gcTime: 30 * 60 * 1000,
  }
}

function adjustSourceUnread(qc: QueryClient, sourceId: number, delta: number) {
  qc.setQueryData<Source[]>(['sources'], (old) =>
    old?.map((s) =>
      s.id === sourceId ? { ...s, unread_count: Math.max(0, s.unread_count + delta) } : s,
    ),
  )
}

// The open article and current view live only in React state, so a page
// reload always started blank — including the reload iOS Safari forces on
// its own after a tab sits idle/backgrounded for a while, which has no
// app-level trigger to hook and can't be prevented. Mirroring both into the
// URL means that reload (from any cause) restores exactly where the reader
// was, and it doubles as a shareable/bookmarkable link to a specific
// article. `source` selection's title isn't known until sources load, so
// it round-trips as an id and gets its title filled in by an effect below.
function selectionToQueryValue(selection: ViewSelection): string {
  if (selection.kind === 'saved') return `view:${selection.view}`
  if (selection.kind === 'questions') return 'view:questions'
  if (selection.kind === 'source') return `source:${selection.sourceId}`
  return `folder:${encodeURIComponent(selection.folder)}`
}

function parseSelectionFromQuery(value: string | null): ViewSelection | null {
  if (!value) return null
  const sep = value.indexOf(':')
  if (sep === -1) return null
  const kind = value.slice(0, sep)
  const raw = value.slice(sep + 1)
  if (kind === 'view' && (raw === 'all' || raw === 'unread' || raw === 'starred')) {
    return { kind: 'saved', view: raw }
  }
  if (kind === 'view' && raw === 'questions') return { kind: 'questions' }
  if (kind === 'source') {
    const sourceId = Number(raw)
    if (!Number.isNaN(sourceId)) return { kind: 'source', sourceId, title: '' }
  }
  if (kind === 'folder' && raw) {
    return { kind: 'folder', folder: decodeURIComponent(raw) }
  }
  return null
}

// Second, independent persistence layer for the same state, alongside the
// URL. Needed because third-party iOS browsers (Chrome, Firefox, Edge — all
// required by Apple to run on WKWebView) don't reliably sync
// history.replaceState back to their own native tab-restoration
// bookkeeping: when the OS reclaims a backgrounded tab's memory and the
// browser later reloads it, it can revert to an older URL than the page's
// actual last state. sessionStorage is a plain per-tab write with no
// dependency on the navigation stack, so it survives that class of bug.
// Stores the whole selection object (title included), so restoring from it
// skips the URL path's title-backfill-after-sources-load step entirely.
const STORAGE_KEY = 'reader-view-state'

function positiveId(value: unknown): number | null {
  const id = typeof value === 'string' ? Number(value) : value
  return typeof id === 'number' && Number.isSafeInteger(id) && id > 0 ? id : null
}

function readStoredViewState(): { selection: ViewSelection | null; articleId: number | null; questionId: number | null } {
  const empty = { selection: null, articleId: null, questionId: null }
  try {
    const raw = sessionStorage.getItem(STORAGE_KEY)
    if (!raw) return empty
    const parsed = JSON.parse(raw)
    return {
      selection: parsed.selection ?? null,
      articleId: positiveId(parsed.articleId),
      questionId: positiveId(parsed.questionId),
    }
  } catch {
    return empty
  }
}

export default function App() {
  const qc = useQueryClient()
  const [selection, setSelection] = useState<ViewSelection>(() => {
    const fromUrl = parseSelectionFromQuery(new URLSearchParams(window.location.search).get('sel'))
    return fromUrl ?? readStoredViewState().selection ?? { kind: 'saved', view: 'unread' }
  })
  const questionsView = selection.kind === 'questions'
  const [openArticleId, setOpenArticleId] = useState<number | null>(() => {
    const fromUrl = new URLSearchParams(window.location.search).get('article')
    return fromUrl === null ? readStoredViewState().articleId : positiveId(fromUrl)
  })
  const [openedQuestionId, setOpenedQuestionId] = useState<number | null>(() => {
    if (openArticleId === null) return null
    const params = new URLSearchParams(window.location.search)
    if (params.has('article')) return positiveId(params.get('question'))
    const saved = readStoredViewState()
    return saved.articleId === openArticleId ? saved.questionId : null
  })
  const [cursorId, setCursorId] = useState<number | null>(null)
  // null = closed. 'list' | 'add' pick which pane the Settings drawer opens
  // on — editing a specific feed happens entirely inside the drawer itself
  // (SettingsDrawer's own pane state), so there's nothing to track here for
  // that case.
  const [settings, setSettings] = useState<'list' | 'add' | null>(null)
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false)
  // Brief friendly message shown when an anonymous visitor clicks an action
  // that's turned off in the public read-only demo (Star/Summarize
  // — see the .toast rule in index.css). Auto-dismisses.
  const [notice, setNotice] = useState<string | null>(null)
  const noticeTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const showNotice = useCallback((message: string) => {
    if (noticeTimerRef.current) clearTimeout(noticeTimerRef.current)
    setNotice(message)
    noticeTimerRef.current = setTimeout(() => setNotice(null), 3200)
  }, [])
  // iOS standalone paints the unreachable strip below the viewport from
  // html/body's background (see index.css) — keep it in sync with whichever
  // full-screen surface is on top so that strip never shows a color seam.
  useEffect(() => {
    document.documentElement.dataset.surface = openArticleId ? 'reader' : 'list'
  }, [openArticleId])

  const sourcesQuery = useQuery({ queryKey: ['sources'], queryFn: api.sources })
  const llmStatusQuery = useQuery({ queryKey: ['llm-status'], queryFn: api.llmStatus })
  // retry:false so a 401 shows the login screen immediately instead of
  // after the default retry backoff; staleTime:Infinity because identity
  // only changes by logging out, which clears the whole cache below.
  const meQuery = useQuery({
    queryKey: ['me'],
    queryFn: api.me,
    retry: false,
    staleTime: Infinity,
  })

  // Only reachable in `required` mode (not this deployment's default) —
  // `optional` mode lets ['sources'] and ['me'] both resolve anonymously
  // (see docs/WORKLOG.md, 2026-09-05), so a 401 here means the deployment
  // truly requires signing in, not just that nobody has yet.
  const needsLogin =
    meQuery.error instanceof UnauthorizedError || sourcesQuery.error instanceof UnauthorizedError

  // ['me'] resolving with a null id means optional-mode anonymous
  // browsing — content renders, but a "Sign in with Google" affordance
  // shows in the sidebar instead of an identity.
  const isAnonymous = meQuery.data?.id == null
  // isAnonymous is also true while ['me'] is still loading, which is right
  // for gating actions but not for telling someone they're signed out: the
  // demo banner and Sign in button wait for the server to say so.
  const knownAnonymous = meQuery.isSuccess && meQuery.data.id == null

  // Completed Google sign-in with an account that isn't on
  // READER_ALLOWED_EMAILS (Apache accepts any Google account; only this
  // app's own allowlist rejects it — see pchauth's starlette_adapter).
  // Surfaced distinctly from plain `isAnonymous` so the feed page can say
  // *why* — "signed in as X, not authorized" — instead of looking
  // identical to never having signed in at all (added 2026-09-07, after
  // the "blank error page" report).
  const wrongAccountEmail =
    meQuery.error instanceof ForbiddenError
      ? meQuery.error.email
      : sourcesQuery.error instanceof ForbiddenError
        ? sourcesQuery.error.email
        : null

  // A source selection restored from the URL only has the id (see
  // parseSelectionFromQuery) — fill in its title once sources have loaded.
  useEffect(() => {
    if (selection.kind === 'source' && selection.title === '' && sourcesQuery.data) {
      const src = sourcesQuery.data.find((s) => s.id === selection.sourceId)
      if (src) setSelection({ kind: 'source', sourceId: src.id, title: src.title })
    }
  }, [selection, sourcesQuery.data])

  // Keep both persistence layers mirroring current view + open article, so
  // a reload (from any cause, including a backgrounded tab's memory being
  // reclaimed) restores it. Two independent layers because the URL one
  // alone isn't reliable on iOS third-party browsers — see
  // readStoredViewState's comment above for why.
  useEffect(() => {
    const params = new URLSearchParams()
    params.set('sel', selectionToQueryValue(selection))
    if (openArticleId !== null) {
      params.set('article', String(openArticleId))
      if (openedQuestionId !== null) params.set('question', String(openedQuestionId))
    }
    const qs = params.toString()
    window.history.replaceState(null, '', qs ? `${window.location.pathname}?${qs}` : window.location.pathname)
    try {
      sessionStorage.setItem(STORAGE_KEY, JSON.stringify({ selection, articleId: openArticleId, questionId: openedQuestionId }))
    } catch {
      /* storage unavailable (private browsing etc) — URL sync above still covers normal reloads */
    }
  }, [selection, openArticleId, openedQuestionId])

  const listParams = useMemo(() => {
    if (selection.kind === 'saved') return { view: selection.view }
    if (selection.kind === 'source') return { view: 'all', source_id: selection.sourceId }
    if (selection.kind === 'questions') return { view: 'all' }
    return { view: 'all', folder: selection.folder }
  }, [selection])

  const articlesQuery = useInfiniteQuery({
    queryKey: ['articles', listParams],
    queryFn: ({ pageParam }) => api.articles({ ...listParams, offset: pageParam }),
    initialPageParam: 0,
    enabled: !questionsView,
    getNextPageParam: (lastPage, allPages) =>
      lastPage.length === ARTICLES_PAGE_SIZE ? allPages.length * ARTICLES_PAGE_SIZE : undefined,
  })

  const openArticleQuery = useQuery({
    ...articleQueryOptions(openArticleId ?? 0),
    enabled: openArticleId !== null,
  })

  const refreshMutation = useMutation({
    mutationFn: () => api.refresh(),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['sources'] })
      void refetchArticleLists(qc)
    },
  })

  const markReadMutation = useMutation({
    mutationFn: (article: ArticleListItem) => api.markRead(article.id),
    onSuccess: (_data, article) => {
      patchArticleCaches(qc, article.id, { is_read: true })
      adjustSourceUnread(qc, article.source_id, -1)
    },
  })

  const toggleReadMutation = useMutation({
    mutationFn: (article: Pick<ArticleListItem, 'id' | 'source_id'>) => api.toggleRead(article.id),
    onSuccess: (data, article) => {
      patchArticleCaches(qc, article.id, { is_read: data.is_read })
      adjustSourceUnread(qc, article.source_id, data.is_read ? -1 : 1)
    },
  })

  const toggleStarMutation = useMutation({
    mutationFn: (id: number) => api.toggleStar(id),
    onSuccess: (data, id) => {
      patchArticleCaches(qc, id, { is_starred: data.is_starred })
    },
  })

  const summarizeMutation = useMutation({
    mutationFn: (id: number) => api.summarize(id, html => {
      qc.setQueryData<SummaryProgress>(summaryProgressKey(id), old => ({ html: html || old?.html || '', pending: true, error: null }))
    }),
    onMutate: (id) => {
      qc.setQueryData<SummaryProgress>(summaryProgressKey(id), old => ({ html: old?.html ?? '', pending: true, error: null }))
    },
    onError: (error, id) => {
      qc.setQueryData<SummaryProgress>(summaryProgressKey(id), old => ({ html: old?.html ?? '', pending: false, error: error.message }))
    },
    onSuccess: (data, id) => {
      patchArticleCaches(qc, id, {
        llm_summary_html: data.summary_html,
        llm_summary_at: data.llm_summary_at,
      })
      qc.setQueryData<SummaryProgress>(summaryProgressKey(id), { html: data.summary_html, pending: false, error: null })
    },
  })

  const markAllReadMutation = useMutation({
    mutationFn: (sourceId: number) => api.markAllRead(sourceId),
    onSuccess: (_data, sourceId) => {
      // Same in-place-patch philosophy as patchArticleCaches/adjustSourceUnread
      // above: flip is_read without removing rows from an already-rendered
      // Unread list, so a bulk mark-read doesn't yank the list out from
      // under the user mid-scroll.
      qc.setQueriesData<ArticlesPages>({ queryKey: ['articles'] }, (old) =>
        old && {
          ...old,
          pages: old.pages.map((page) =>
            page.map((a) => (a.source_id === sourceId ? { ...a, is_read: true } : a)),
          ),
        },
      )
      qc.setQueriesData<Article>({ queryKey: ['article'] }, (old) =>
        old && old.source_id === sourceId ? { ...old, is_read: true } : old,
      )
      qc.setQueryData<Source[]>(['sources'], (old) =>
        old?.map((s) => (s.id === sourceId ? { ...s, unread_count: 0 } : s)),
      )
    },
  })

  const markAllUnreadReadMutation = useMutation({
    mutationFn: () => api.markAllUnreadRead(),
    onSuccess: () => {
      // Global version of markAllReadMutation above — every article, not
      // scoped to one source_id, so every source's unread_count zeroes too.
      qc.setQueriesData<ArticlesPages>({ queryKey: ['articles'] }, (old) =>
        old && {
          ...old,
          pages: old.pages.map((page) => page.map((a) => ({ ...a, is_read: true }))),
        },
      )
      qc.setQueriesData<Article>({ queryKey: ['article'] }, (old) =>
        old ? { ...old, is_read: true } : old,
      )
      qc.setQueryData<Source[]>(['sources'], (old) =>
        old?.map((s) => ({ ...s, unread_count: 0 })),
      )
    },
  })

  // Both `#article-list` and `#sidebar-scroll` empty their contents while
  // the reader is open (see the `hidden`/`inert` handling in ArticleList and
  // Sidebar) so VoiceOver has nothing behind the reader to fall back onto —
  // but an emptied scroll container clamps its own scrollTop to 0, and nothing
  // restores that automatically once content comes back. Captured here, at
  // the one place every "open an article" path funnels through (a row
  // click and the j/k+o/Enter keyboard shortcut below both call
  // `openArticle`), and written back in `closeArticle`.
  const savedListScrollRef = useRef(0)
  const savedSidebarScrollRef = useRef(0)

  const openArticle = useCallback(
    (article: ArticleListItem) => {
      savedListScrollRef.current = document.getElementById('article-list')?.scrollTop ?? 0
      savedSidebarScrollRef.current = document.getElementById('sidebar-scroll')?.scrollTop ?? 0
      setOpenArticleId(article.id)
      setOpenedQuestionId(null)
      setCursorId(article.id)
      // Anonymous visitors browse read-only — read state can't persist for
      // them server-side (require_user_id rejects the write), so skip the
      // call entirely rather than firing a request that's just going to 401.
      if (!article.is_read && !isAnonymous) markReadMutation.mutate(article)
    },
    [markReadMutation, isAnonymous],
  )

  // Closing unmounts the reader (which held VO/keyboard focus), so without
  // hand-off the focus silently drops to the top of the document — send it
  // back to the row the article was opened from, matching where j/k leaves
  // the cursor (see the `data-article-id` lookup in the keydown handler
  // below), and restore both scroll containers to where openArticle found
  // them. rAF because none of this exists/has its content back — the row,
  // and the list/sidebar's real children — until this state update commits.
  const closeArticle = useCallback(() => {
    setOpenedQuestionId(null)
    setOpenArticleId((id) => {
      if (id !== null) {
        requestAnimationFrame(() => {
          const row = document.querySelector<HTMLElement>(`[data-article-id="${id}"]`)
          row?.focus()
          const list = document.getElementById('article-list')
          if (list) list.scrollTop = savedListScrollRef.current
          const sidebarScroll = document.getElementById('sidebar-scroll')
          if (sidebarScroll) sidebarScroll.scrollTop = savedSidebarScrollRef.current
        })
      }
      return null
    })
  }, [])

  const openQuestion = (articleId: number, questionId: number) => {
    savedSidebarScrollRef.current = document.getElementById('sidebar-scroll')?.scrollTop ?? 0
    setOpenedQuestionId(questionId)
    setOpenArticleId(articleId)
  }

  useEffect(() => {
    if (openArticleId !== null && openArticleQuery.isError && !openArticleQuery.data) {
      closeArticle()
      showNotice('Couldn’t open this article.')
    }
  }, [openArticleId, openArticleQuery.isError, openArticleQuery.data, closeArticle, showNotice])

  const articles = useMemo(() => articlesQuery.data?.pages.flat() ?? [], [articlesQuery.data])

  // openArticleQuery.data is undefined for a beat whenever openArticleId
  // changes (React Query resets it while the new query loads) — without a
  // fallback, ArticleReader would unmount and flash the list underneath on
  // every prev/next navigation. The list item (ArticleListItem) no longer
  // carries content_html/llm_summary_html (see api.ts), so the placeholder
  // built from it renders blank body fields; ArticleReader's `loading` prop
  // (driven by openArticleQuery.isLoading below) covers that gap with its
  // skeleton rather than flashing empty content. The query result swaps in
  // once it lands.
  const openArticleListItem = articles.find((a) => a.id === openArticleId)
  // When both exist, read/star flags come from the list item: opening an
  // article fires markRead alongside the article fetch, and if the GET was
  // served before the POST landed its stale is_read: false overwrites the
  // patch in the ['article', id] cache. The list cache is only ever patched
  // in place, so it doesn't race — and the reader's unread toggle shows it.
  const openArticleDisplayData: Article | undefined =
    (openArticleQuery.data &&
      (openArticleListItem
        ? {
            ...openArticleQuery.data,
            is_read: openArticleListItem.is_read,
            is_starred: openArticleListItem.is_starred,
          }
        : openArticleQuery.data)) ??
    (openArticleListItem && {
      ...openArticleListItem,
      content_html: '',
      llm_summary_html: null,
    })

  // Drives `inert` on the sidebar and article list while the reader overlay
  // sits on top of them — without it, VoiceOver's swipe/rotor navigation
  // walks straight past the fixed-position overlay into content that isn't
  // visible on screen (both panes stay mounted underneath; see App.tsx's
  // render below and index.css's `.reader-overlay`).
  const readerOpen = openArticleId !== null
  const readerLoading = readerOpen && (!openArticleDisplayData || (openedQuestionId !== null && meQuery.isPending))

  const openArticleIndex = questionsView ? -1 : articles.findIndex((a) => a.id === openArticleId)
  const hasPrev = openArticleIndex > 0
  const hasLoadedNext = openArticleIndex !== -1 && openArticleIndex < articles.length - 1
  // Past the last loaded article, Next (and the swipe) carries on into the
  // list's next page rather than stopping at whatever happened to load.
  const hasNext = hasLoadedNext || (openArticleIndex !== -1 && articlesQuery.hasNextPage)

  // Prefetch the articles on either side once the open one has loaded, so
  // Next/Previous (and ←/→) render from cache instead of showing the
  // skeleton for a full round trip. Waiting for the current article keeps
  // the prefetches from competing with it on a slow connection. Fetching an
  // article doesn't mark it read — only openArticle does that.
  const prevArticleId = hasPrev ? articles[openArticleIndex - 1].id : null
  const nextArticleId = hasLoadedNext ? articles[openArticleIndex + 1].id : null
  const openArticleLoaded = openArticleQuery.isSuccess
  useEffect(() => {
    if (!openArticleLoaded) return
    for (const id of [nextArticleId, prevArticleId]) {
      if (id !== null) void qc.prefetchQuery(articleQueryOptions(id))
    }
  }, [qc, openArticleLoaded, nextArticleId, prevArticleId])

  const goToOffset = useCallback(
    (offset: number) => {
      if (openArticleIndex === -1) return
      const next = articles[openArticleIndex + offset]
      if (next) openArticle(next)
    },
    [articles, openArticleIndex, openArticle],
  )
  const goPrev = useCallback(() => goToOffset(-1), [goToOffset])
  const { hasNextPage, isFetchingNextPage, fetchNextPage } = articlesQuery
  // So a page that lands after the reader was closed or moved on doesn't
  // yank it back to where Next was pressed.
  const openArticleIdRef = useRef(openArticleId)
  openArticleIdRef.current = openArticleId
  const goNext = useCallback(() => {
    if (hasLoadedNext || !hasNextPage) {
      goToOffset(1)
      return
    }
    if (isFetchingNextPage) return
    const fromId = openArticleId
    void fetchNextPage().then((res) => {
      if (openArticleIdRef.current !== fromId) return
      const list = res.data?.pages.flat() ?? []
      const idx = list.findIndex((a) => a.id === fromId)
      const next = idx === -1 ? undefined : list[idx + 1]
      if (next) openArticle(next)
    })
  }, [hasLoadedNext, hasNextPage, isFetchingNextPage, fetchNextPage, goToOffset, openArticleId, openArticle])

  // keyboard: j/k move, o/Enter open, Esc close (handled in reader), m toggle, r refresh
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement)?.tagName
      if (tag === 'TEXTAREA' || tag === 'INPUT') return
      if (openArticleId !== null || questionsView) return // native controls in My questions

      if (e.key === 'j' || e.key === 'k') {
        e.preventDefault()
        const idx = articles.findIndex((a) => a.id === cursorId)
        const nextIdx =
          e.key === 'j'
            ? Math.min(idx + 1, articles.length - 1)
            : Math.max(idx - 1, 0)
        const next = articles[nextIdx === -1 ? 0 : nextIdx]
        if (next) {
          setCursorId(next.id)
          document
            .querySelector(`[data-article-id="${next.id}"]`)
            ?.scrollIntoView({ block: 'nearest' })
        }
      } else if (e.key === 'o' || e.key === 'Enter') {
        const current = articles.find((a) => a.id === cursorId)
        if (current) openArticle(current)
      } else if (e.key === 'm' && !isAnonymous) {
        const current = articles.find((a) => a.id === cursorId)
        if (current) toggleReadMutation.mutate(current)
      } else if (e.key === 'r' && !isAnonymous) {
        refreshMutation.mutate()
      }
    }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  }, [articles, cursorId, openArticleId, openArticle, toggleReadMutation, refreshMutation, isAnonymous, questionsView])

  const totalUnread = (sourcesQuery.data ?? []).reduce((n, s) => n + s.unread_count, 0)
  const totalStarred = articles.filter((a) => a.is_starred).length

  const headerTitle =
    selection.kind === 'saved'
      ? VIEW_TITLES[selection.view]
      : selection.kind === 'source'
        ? selection.title
        : selection.kind === 'folder' ? selection.folder : 'My questions'

  if (needsLogin) {
    // `required` mode only — Apache owns login entirely in
    // trusted_header mode, so there's nothing for this app to render but
    // a link that triggers the gateway's redirect (see
    // docs/superpowers/specs/2026-09-05-consolidated-login-design.md in
    // the pchauth repo). /reader/login is a dedicated Apache <Location>
    // that overrides the vhost-wide OIDCUnAuthAction pass back to `auth`
    // (same pattern as /pages/) — mod_auth_openidc has no query-string
    // trigger to force a login on a `pass` location, so a real protected
    // sub-path is the only mechanism. Must be a real `<a href>` (full
    // top-level navigation), not a fetch/JS redirect: a PWA installed to
    // an iOS home screen has no address bar, so this link is the only
    // way to reach Google sign-in from inside it.
    return (
      <div className="signed-out-shell">
        <p>Sign-in required.</p>
        <a className="signin-link" href={SIGNIN_URL}>
          Sign in with Google
        </a>
      </div>
    )
  }

  return (
    <div className="shell">
      <Sidebar
        sources={sourcesQuery.data ?? []}
        selection={selection}
        onSelect={setSelection}
        totalUnread={totalUnread}
        totalStarred={totalStarred}
        onRefresh={() => refreshMutation.mutate()}
        refreshing={refreshMutation.isPending}
        onOpenConfig={() => setSettings('list')}
        mobileOpen={mobileSidebarOpen}
        onCloseMobile={() => setMobileSidebarOpen(false)}
        onMarkAllRead={(sourceId) => markAllReadMutation.mutate(sourceId)}
        onMarkAllUnreadRead={() => markAllUnreadReadMutation.mutate()}
        username={meQuery.data?.username ?? undefined}
        inert={readerOpen}
        // Nothing in the sidebar mutates anything for an anonymous
        // visitor — feeds and read state can't be changed without an
        // account (see require_user_id server-side). Hiding these
        // controls entirely (rather than showing them disabled with an
        // error) is simpler and more honest than exposing buttons that
        // would just 401.
        readOnly={isAnonymous}
        showSignIn={knownAnonymous}
      />

      <div className="main" inert={readerOpen}>
        {wrongAccountEmail ? (
          <div className="readonly-banner readonly-banner--warn">
            ⚠️ Signed in as {wrongAccountEmail}, which isn't authorized for this reader. You're
            viewing the public read-only demo instead.
          </div>
        ) : (
          knownAnonymous && (
            <div className="readonly-banner">
              <span className="readonly-banner__long">
                You're viewing a public demo of OpenReader — browse and read freely. This is a
                read-only view, so marking articles read, starring, summarizing, and changing
                feeds aren't available.{' '}
              </span>
              <span className="readonly-banner__short">Read-only demo · </span>
              <a className="signin-link" href={SIGNIN_URL}>
                Sign in
              </a>
            </div>
          )
        )}
        {/* `inert` alone isn't a reliable guarantee on iOS: a documented
            Safari 26 VoiceOver regression lets the virtual cursor keep
            navigating into content that's still in the DOM even when it's
            `inert` (https://discussions.apple.com/thread/256161078) — when
            focus is lost, VoiceOver falls back to whatever's nearest by
            screen position to where it last was, and an inert-but-present
            article row is still a candidate (this is almost certainly why
            titles from the list kept getting read with the reader open).
            `inert` is kept for browsers where it behaves correctly (and for
            pointer/keyboard blocking); not rendering the header, and
            handing ArticleList `hidden` to empty out its rows, closes the
            gap for everyone else — there's nothing left for VO to fall back
            to. ArticleList itself stays mounted (see its `hidden` prop) so
            the list's own scroll position survives the reader opening and
            closing, rather than resetting to the top every time. */}
        {!readerOpen && (
          <div className="main__header">
            <div className="main__header-inner">
              <button
                className="mobile-menu-btn"
                onClick={() => setMobileSidebarOpen(true)}
                aria-label="Open menu"
              >
                <Icon name="menu" />
              </button>
              <div>
                <span className="main__title">{headerTitle}</span>
                {/* Hidden until the list arrives, rather than "0 items". */}
                {!questionsView && !articlesQuery.isPending && (
                  <span className="main__title-count">
                    {articles.length}
                    {articlesQuery.hasNextPage ? '+' : ''} items
                  </span>
                )}
              </div>
            </div>
          </div>
        )}
        {questionsView ? (
          !isAnonymous ? (
            <QuestionsList hidden={readerOpen} onOpen={openQuestion} />
          ) : !readerOpen && (
            <p className="questions-list__status">{meQuery.isPending ? 'Loading questions…' : 'Sign in to see your questions.'}</p>
          )
        ) : <ArticleList
          articles={articles}
          selectedId={cursorId}
          onOpen={openArticle}
          hasMore={articlesQuery.hasNextPage}
          loadingMore={articlesQuery.isFetchingNextPage}
          onLoadMore={() => articlesQuery.fetchNextPage()}
          listKey={selectionToQueryValue(selection)}
          onRefresh={() => refreshMutation.mutate()}
          refreshing={refreshMutation.isPending}
          refreshEnabled={!isAnonymous}
          loading={articlesQuery.isPending}
          hidden={readerOpen}
        />}
      </div>

      {readerLoading && (
        <div className="reader-overlay" role="dialog" aria-modal="true" aria-label="Opening article"
          onKeyDown={(event) => { if (event.key === 'Escape') closeArticle() }}>
          <div className="reader-bar">
            <button className="icon-btn" onClick={closeArticle} autoFocus aria-label="Close article">
              <Icon name="back" />
            </button>
          </div>
          <p className="questions-list__status" role="status">Opening article…</p>
        </div>
      )}
      {readerOpen && !readerLoading && openArticleDisplayData && (
        <ArticleReader
          article={openArticleDisplayData}
          openedQuestionId={isAnonymous ? null : openedQuestionId}
          loading={openArticleQuery.isLoading}
          onClose={closeArticle}
          onToggleStar={() =>
            isAnonymous
              ? showNotice("Starring isn't available in this read-only demo — sign in to save articles.")
              : toggleStarMutation.mutate(openArticleId)
          }
          onToggleRead={() =>
            isAnonymous
              ? showNotice("Read state isn't saved in this read-only demo — sign in to track unread articles.")
              : toggleReadMutation.mutate(openArticleDisplayData)
          }
          onSummarize={() =>
            isAnonymous
              ? showNotice('AI summaries are turned off in this read-only demo to avoid unexpected costs.')
              : !qc.getQueryData<SummaryProgress>(summaryProgressKey(openArticleId))?.pending && summarizeMutation.mutate(openArticleId)
          }
          llmEnabled={(llmStatusQuery.data?.enabled ?? false) && !isAnonymous}
          chatEnabled={(llmStatusQuery.data?.enabled ?? false) && !isAnonymous}
          onPrev={goPrev}
          onNext={goNext}
          hasPrev={hasPrev}
          hasNext={hasNext}
          prevItem={hasPrev ? articles[openArticleIndex - 1] : null}
          nextItem={hasLoadedNext ? articles[openArticleIndex + 1] : null}
        />
      )}

      {settings !== null && (
        <SettingsDrawer
          sources={sourcesQuery.data ?? []}
          onClose={() => setSettings(null)}
          initialPane={settings === 'add' ? { kind: 'add' } : { kind: 'list' }}
          onSaved={() => {
            qc.invalidateQueries({ queryKey: ['sources'] })
            void refetchArticleLists(qc)
          }}
        />
      )}

      {notice && <div className="toast">{notice}</div>}
    </div>
  )
}
