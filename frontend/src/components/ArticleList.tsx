import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { api, questionsQueryKey, type ArticleListItem } from '../api'
import { Icon } from './Icon'

// Pull-to-refresh tuning — see docs/superpowers/specs/2026-08-21-pull-to-refresh-design.md.
const PULL_RESISTANCE = 0.5
const PULL_MAX = 96
const PULL_THRESHOLD = 64

function timeAgo(iso: string | null): string {
  if (!iso) return ''
  const then = new Date(iso).getTime()
  const diffMin = Math.round((Date.now() - then) / 60000)
  if (diffMin < 1) return 'now'
  if (diffMin < 60) return `${diffMin}m`
  const diffHr = Math.round(diffMin / 60)
  if (diffHr < 24) return `${diffHr}h`
  const diffDay = Math.round(diffHr / 24)
  if (diffDay < 30) return `${diffDay}d`
  return new Date(iso).toLocaleDateString()
}

// Touch-driven pull-to-refresh on a scroll container. Raw DOM listeners
// (not React's synthetic touch handlers) because touchmove needs
// { passive: false } to preventDefault() the native rubber-band bounce
// while a pull is in progress — otherwise the custom indicator visually
// fights the browser's own overscroll.
function usePullToRefresh(
  scrollRef: React.RefObject<HTMLDivElement | null>,
  onRefresh: () => void,
  refreshing: boolean,
  enabled: boolean,
) {
  const [pullDistance, setPullDistance] = useState(0)
  const startYRef = useRef<number | null>(null)
  const refreshingRef = useRef(refreshing)
  refreshingRef.current = refreshing

  useEffect(() => {
    if (!enabled) {
      startYRef.current = null
      setPullDistance(0)
      return
    }

    const el = scrollRef.current
    if (!el) return

    function onTouchStart(e: TouchEvent) {
      if (refreshingRef.current || el!.scrollTop !== 0) {
        startYRef.current = null
        return
      }
      startYRef.current = e.touches[0].clientY
    }

    function onTouchMove(e: TouchEvent) {
      if (startYRef.current === null) return
      const rawDelta = e.touches[0].clientY - startYRef.current
      if (rawDelta <= 0) {
        setPullDistance(0)
        return
      }
      e.preventDefault()
      setPullDistance(Math.min(rawDelta * PULL_RESISTANCE, PULL_MAX))
    }

    function onTouchEnd() {
      if (startYRef.current === null) return
      startYRef.current = null
      setPullDistance((distance) => {
        if (distance >= PULL_THRESHOLD) {
          onRefresh()
          // Held at the threshold (not the raw drag distance) so the
          // indicator doesn't jump/snap once the finger lifts — it settles
          // to the "refreshing" resting height instead.
          return PULL_THRESHOLD
        }
        return 0
      })
    }

    el.addEventListener('touchstart', onTouchStart, { passive: true })
    el.addEventListener('touchmove', onTouchMove, { passive: false })
    el.addEventListener('touchend', onTouchEnd, { passive: true })
    el.addEventListener('touchcancel', onTouchEnd, { passive: true })
    return () => {
      el.removeEventListener('touchstart', onTouchStart)
      el.removeEventListener('touchmove', onTouchMove)
      el.removeEventListener('touchend', onTouchEnd)
      el.removeEventListener('touchcancel', onTouchEnd)
    }
  }, [scrollRef, onRefresh, enabled])

  // Refresh finished — animate the indicator back to resting.
  useEffect(() => {
    if (!refreshing) setPullDistance(0)
  }, [refreshing])

  return pullDistance
}

function PullIndicator({ pullDistance, refreshing }: { pullDistance: number; refreshing: boolean }) {
  if (pullDistance === 0 && !refreshing) return null
  const ready = pullDistance >= PULL_THRESHOLD
  const label = refreshing ? 'Refreshing…' : ready ? 'Release to refresh' : 'Pull to refresh'
  const rotation = refreshing ? 0 : Math.min((pullDistance / PULL_THRESHOLD) * 180, 180)
  return (
    <div
      className="pull-indicator"
      style={{ height: refreshing ? PULL_THRESHOLD : pullDistance }}
    >
      <span
        className={`pull-indicator__icon ${refreshing ? 'spinning' : ''} ${ready ? 'ready' : ''}`}
        style={refreshing ? undefined : { transform: `rotate(${rotation}deg)` }}
      >
        ⟳
      </span>
      <span className={`pull-indicator__label ${ready || refreshing ? 'ready' : ''}`}>{label}</span>
    </div>
  )
}

function ArticleRowSkeleton() {
  return (
    <div className="article-row article-row--skeleton" aria-hidden="true">
      <span className="article-row__unread-dot is-read" />
      <div className="article-row__main">
        <div className="skeleton-line skeleton-line--meta" />
        <div className="skeleton-line skeleton-line--title" />
        <div className="skeleton-line skeleton-line--excerpt" />
      </div>
    </div>
  )
}

interface Props {
  articles: ArticleListItem[]
  selectedId: number | null
  onOpen: (article: ArticleListItem) => void
  hasMore?: boolean
  loadingMore?: boolean
  onLoadMore?: () => void
  // Identifies which view/source/folder is currently showing (e.g.
  // "view:unread", "source:12") — ArticleList stays mounted across
  // switches between them, so without this the scroll container keeps
  // whatever scrollTop the previous list was left at.
  listKey: string
  onRefresh: () => void
  refreshing: boolean
  // Anonymous read-only browsing cannot start a refresh. Disable the
  // gesture itself as well as its callback so a pull cannot leave the list
  // stuck at the "Release to refresh" resting height.
  refreshEnabled?: boolean
  // True while the initial fetch for the current view is still in flight —
  // distinct from `refreshing` (a user-triggered re-fetch of an already
  // loaded list). Without this the list rendered "Nothing here yet" for the
  // whole first fetch, which reads as broken rather than loading.
  loading?: boolean
  // True while the reader overlay is open on top of the list. Renders the
  // scroll container with no children — nothing left for VoiceOver to read
  // or fall back to (see App.tsx's `readerOpen` comment) — while keeping
  // the container's own DOM node (and its scrollTop) alive throughout, so
  // closing the reader doesn't scroll the list back to the top.
  hidden?: boolean
}

export function ArticleList({
  articles,
  selectedId,
  onOpen,
  hasMore,
  loadingMore,
  onLoadMore,
  listKey,
  onRefresh,
  refreshing,
  refreshEnabled = true,
  loading,
  hidden,
}: Props) {
  const scrollRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    scrollRef.current?.scrollTo({ top: 0 })
  }, [listKey])
  const pullDistance = usePullToRefresh(scrollRef, onRefresh, refreshing, refreshEnabled)

  // Checked first, ahead of the loading/empty states below — same
  // "article-list" id/ref every branch uses, so React keeps this as one
  // continuous DOM node (and scroll position) as it switches between them.
  if (hidden) {
    return <div className="article-list" id="article-list" ref={scrollRef} />
  }

  if (articles.length === 0 && loading) {
    return (
      <div className="article-list" id="article-list" ref={scrollRef}>
        <PullIndicator pullDistance={pullDistance} refreshing={refreshing} />
        {Array.from({ length: 8 }, (_, i) => (
          <ArticleRowSkeleton key={i} />
        ))}
      </div>
    )
  }

  if (articles.length === 0) {
    return (
      <div className="article-list" id="article-list" ref={scrollRef}>
        <PullIndicator pullDistance={pullDistance} refreshing={refreshing} />
        <div className="empty-state">
          <div className="empty-state__icon">◧</div>
          <div className="empty-state__title">Nothing here yet</div>
          <div className="empty-state__hint">
            Press <kbd>r</kbd> or hit Refresh to pull the latest items, or adjust your filters in
            Configure.
          </div>
        </div>
      </div>
    )
  }

  return (
    <div className="article-list" id="article-list" ref={scrollRef}>
      <PullIndicator pullDistance={pullDistance} refreshing={refreshing} />
      {articles.map((a) => (
        <div
          key={a.id}
          data-article-id={a.id}
          className={`article-row ${a.is_read ? 'read' : ''} ${a.id === selectedId ? 'selected' : ''}`}
          onClick={() => onOpen(a)}
          // Focusable only for the row the reader was last opened from, so
          // closing the reader has somewhere legitimate to hand focus back
          // to (App.tsx's closeArticle) — see the plan's "reader-only"
          // scope note: rows aren't made keyboard-activatable in general.
          tabIndex={a.id === selectedId ? -1 : undefined}
        >
          <span className={`article-row__unread-dot ${a.is_read ? 'is-read' : ''}`} />
          <div className="article-row__main">
            <div className="article-row__meta">
              <span className="article-row__source">{a.source_title}</span>
              <span>·</span>
              <span>{timeAgo(a.published_at)}</span>
            </div>
            <h3 className="article-row__title">{a.title}</h3>
            {a.excerpt && <p className="article-row__excerpt">{a.excerpt}</p>}
          </div>
          {a.top_image_path && (
            <img className="article-row__thumb" src={a.top_image_path} alt="" loading="lazy" />
          )}
          {a.is_starred && <span className="article-row__star">★</span>}
        </div>
      ))}
      {hasMore && (
        <button className="load-more-btn" onClick={onLoadMore} disabled={loadingMore}>
          {loadingMore ? 'Loading…' : 'Load more'}
        </button>
      )}
    </div>
  )
}

const QUESTION_ARTICLE_PAGE_SIZE = 40
const questionDate = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium' })

export function QuestionsList({ hidden, onOpen }: {
  hidden: boolean
  onOpen: (articleId: number, questionId: number) => void
}) {
  const [search, setSearch] = useState('')
  const [query, setQuery] = useState('')
  const [expandedId, setExpandedId] = useState<number | null>(null)
  const scrollRef = useRef<HTMLDivElement>(null)
  const returnTo = useRef<{ trigger: HTMLButtonElement; scrollTop: number } | null>(null)
  const history = useInfiniteQuery({
    queryKey: [...questionsQueryKey, 'articles', query],
    queryFn: ({ pageParam }) => api.questionArticles(query, pageParam, QUESTION_ARTICLE_PAGE_SIZE),
    initialPageParam: null as number | null,
    getNextPageParam: (page) => page.length === QUESTION_ARTICLE_PAGE_SIZE
      ? page.at(-1)?.latest_question_id
      : undefined,
  })

  useEffect(() => {
    const timer = window.setTimeout(() => setQuery(search.trim()), 180)
    return () => window.clearTimeout(timer)
  }, [search])

  useLayoutEffect(() => {
    if (hidden || !returnTo.current) return
    const { trigger, scrollTop } = returnTo.current
    returnTo.current = null
    const container = scrollRef.current
    if (!container || !trigger.isConnected) return
    container.scrollTop = scrollTop
    const bounds = container.getBoundingClientRect()
    const button = trigger.getBoundingClientRect()
    if (button.top < bounds.top || button.bottom > bounds.bottom) {
      trigger.scrollIntoView({ block: 'nearest' })
    }
    trigger.focus({ preventScroll: true })
  }, [hidden])

  const rows = history.data?.pages.flat() ?? []

  return (
    <div className="questions-list" ref={scrollRef} hidden={hidden}>
      <div className="questions-list__inner">
        <input
          className="questions-list__search"
          type="search"
          aria-label="Search questions and articles"
          placeholder="Search questions and articles"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
        {history.isPending ? (
          <p className="questions-list__status" role="status">Loading questions…</p>
        ) : history.isError && !history.data ? (
          <p className="questions-list__status" role="status">
            Couldn’t load your questions. <button className="chat-panel__link" onClick={() => history.refetch()}>Retry</button>
          </p>
        ) : rows.length === 0 && (
          <p className="questions-list__status" role="status">
            {query ? 'No matching questions or articles.' : 'Questions you ask in article chats will appear here.'}
          </p>
        )}
        {rows.map((row) => {
          const expanded = expandedId === row.article_id
          return (
            <div className="questions-list__article" key={row.article_id}>
              <button
                className="questions-list__row"
                aria-expanded={expanded}
                onClick={() => setExpandedId(expanded ? null : row.article_id)}
              >
                <span className="questions-list__title">{row.title}</span>
                <span className="questions-list__preview">{row.preview}</span>
                <span className="questions-list__meta">
                  {row.question_count} {row.question_count === 1 ? 'question' : 'questions'} · <time dateTime={row.last_asked_at}>{questionDate.format(new Date(row.last_asked_at))}</time>
                </span>
                <Icon name="chevronRight" size={17} />
              </button>
              {expanded && (
                <ArticleQuestions articleId={row.article_id} onOpen={(questionId, trigger) => {
                  returnTo.current = { trigger, scrollTop: scrollRef.current?.scrollTop ?? 0 }
                  onOpen(row.article_id, questionId)
                }} />
              )}
            </div>
          )
        })}
        {history.hasNextPage && (
          <button className="load-more-btn" onClick={() => history.fetchNextPage()} disabled={history.isFetchingNextPage}>
            {history.isFetchingNextPage ? 'Loading…' : history.isFetchNextPageError ? 'Retry loading questions' : 'Load more'}
          </button>
        )}
      </div>
    </div>
  )
}

function ArticleQuestions({ articleId, onOpen }: {
  articleId: number
  onOpen: (questionId: number, trigger: HTMLButtonElement) => void
}) {
  const questions = useQuery({
    queryKey: [...questionsQueryKey, 'article', articleId],
    queryFn: () => api.articleQuestions(articleId),
  })
  if (questions.isPending) return <p className="questions-list__status" role="status">Loading conversation…</p>
  if (questions.isError && !questions.data) {
    return <p className="questions-list__status" role="status">
      Couldn’t load this conversation. <button className="chat-panel__link" onClick={() => questions.refetch()}>Retry</button>
    </p>
  }
  if (!questions.data?.length) return <p className="questions-list__status">No questions for this article.</p>
  return (
    <div className="questions-list__exchanges">
      {questions.data.map((question) => (
        <details className="questions-list__exchange" key={question.id}>
          <summary>{question.question}</summary>
          {question.answer_html
            ? <div className="reader-body questions-list__answer" dangerouslySetInnerHTML={{ __html: question.answer_html }} />
            : <p className="questions-list__status">No answer saved.</p>}
          <button className="chat-panel__link" onClick={(e) => onOpen(question.id, e.currentTarget)}>Open in article</button>
        </details>
      ))}
    </div>
  )
}
