import { useEffect, useId, useRef, useState, type RefObject, type WheelEvent as ReactWheelEvent } from 'react'
import { useQuery } from '@tanstack/react-query'
import { API_BASE, api, chatQueryKey, type Article, type ArticleListItem } from '../api'
import { useSwipeNav } from '../useSwipeNav'
import { ChatPanel } from './ChatPanel'
import { CHAT_FULLSCREEN_QUERY, primeKeyboard } from '../chatLayout'
import { Icon } from './Icon'

type ViewMode = 'full' | 'summary'

interface Props {
  article: Article
  loading: boolean
  onClose: () => void
  onToggleStar: () => void
  onToggleRead: () => void
  onSummarize: () => void
  summarizing: boolean
  llmEnabled: boolean
  /** Article chat available: LLM on and a signed-in account. */
  chatEnabled: boolean
  onPrev: () => void
  onNext: () => void
  hasPrev: boolean
  hasNext: boolean
  /** Neighbors for the swipe peek cards. Null with hasNext set means the
   *  next article is on a list page that hasn't loaded yet. */
  prevItem: ArticleListItem | null
  nextItem: ArticleListItem | null
}

function fullDate(iso: string | null): string {
  if (!iso) return ''
  const d = new Date(iso)
  // Compare local calendar days, not 24h windows, so 11pm yesterday still
  // reads "Yesterday" at 1am today.
  const startOfDay = (t: Date) => new Date(t.getFullYear(), t.getMonth(), t.getDate()).getTime()
  const dayDiff = Math.round((startOfDay(new Date()) - startOfDay(d)) / 86_400_000)
  if (dayDiff === 0) return 'Today'
  if (dayDiff === 1) return 'Yesterday'
  return d.toLocaleDateString(undefined, {
    year: 'numeric',
    month: 'long',
    day: 'numeric',
  })
}

// Article bodies are sanitized server-side at ingest time with every
// <img src> already rewritten to the root-absolute path "/api/img?url=..."
// (backend/app/ingest/textutil.py's proxy_image_urls) — that happened once,
// so existing rows in the DB carry the unprefixed path regardless of which
// base this build is served from. Prefixing it here at render time, rather
// than in the backend or via a migration, covers both existing and future
// rows with one change. A no-op when API_BASE is '' (root deploy/dev).
function withApiBase(html: string): string {
  if (!API_BASE) return html
  return html.replaceAll('"/api/img?', `"${API_BASE}/api/img?`)
}

// Rows ingested since 2026-10-27 already carry loading="lazy" on every image
// after the first (proxy_image_urls). This gives older rows the same
// treatment at render time, so opening one doesn't fetch every image through
// the proxy at once. Images that already say how to load are left alone.
function withLazyImages(html: string): string {
  let seen = 0
  return html.replace(/<img\b(?![^>]*\sloading=)/gi, (tag) => (seen++ === 0 ? tag : `${tag} loading="lazy"`))
}

export function ArticleReader({
  article,
  loading,
  onClose,
  onToggleStar,
  onToggleRead,
  onSummarize,
  summarizing,
  llmEnabled,
  chatEnabled,
  onPrev,
  onNext,
  hasPrev,
  hasNext,
  prevItem,
  nextItem,
}: Props) {
  // The chat panel belongs to the article it was opened on: moving to
  // another article closes it.
  const [chatOpen, setChatOpen] = useState(false)
  const chatOpenRef = useRef(chatOpen)
  chatOpenRef.current = chatOpen
  const [chatFor, setChatFor] = useState(article.id)
  if (chatFor !== article.id) {
    setChatFor(article.id)
    setChatOpen(false)
  }
  // Loaded on open (cheap) so the chat button can show a dot for an existing thread and
  // the panel opens already filled.
  const chatThread = useQuery({
    queryKey: chatQueryKey(article.id),
    queryFn: () => api.getChat(article.id),
    enabled: chatEnabled,
  })
  const hasChat = (chatThread.data?.messages.length ?? 0) > 0
  // Whether the chat's input takes focus as it opens. Always on desktop.
  // Full-screen (phone): only for a new conversation, since the keyboard
  // would cover half of an existing one.
  const [chatFocus, setChatFocus] = useState(false)
  const toggleChat = () => {
    if (chatOpenRef.current) {
      setChatOpen(false)
      return
    }
    const fullscreen = window.matchMedia(CHAT_FULLSCREEN_QUERY).matches
    const focus = !fullscreen || !hasChat
    if (focus && fullscreen) primeKeyboard()
    setChatFocus(focus)
    setChatOpen(true)
  }
  const toggleChatRef = useRef(toggleChat)
  toggleChatRef.current = toggleChat

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null
      if (target && (target.tagName === 'TEXTAREA' || target.tagName === 'INPUT' || target.isContentEditable)) {
        // Typing in the chat box: only Esc means something here — close chat.
        if (e.key === 'Escape') setChatOpen(false)
        return
      }
      if (e.key === 'c' && chatEnabled && !e.metaKey && !e.ctrlKey && !e.altKey) {
        // The chat input takes focus as this keystroke is handled; without
        // this, the 'c' would land in it.
        e.preventDefault()
        toggleChatRef.current()
      }
      else if (e.key === 'Escape') {
        // Esc closes the chat first, then the article.
        if (chatOpenRef.current) setChatOpen(false)
        else onClose()
      }
      else if (e.key === 'ArrowLeft' && hasPrev) onPrev()
      else if (e.key === 'ArrowRight' && hasNext) onNext()
      else if (e.key === 'm' && !e.metaKey && !e.ctrlKey && !e.altKey) onToggleRead()
    }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  }, [onClose, onPrev, onNext, onToggleRead, hasPrev, hasNext, chatEnabled])

  const scrollRef = useRef<HTMLDivElement>(null)
  const stageRef = useRef<HTMLDivElement>(null)
  const trackRef = useRef<HTMLDivElement>(null)
  useSwipeNav({
    trackRef,
    surfaceRef: stageRef,
    canPrev: hasPrev,
    canNext: hasNext,
    onPrev,
    onNext,
    articleKey: article.id,
    enabled: !chatOpen,
  })
  const hint = usePageTurnHint(stageRef, hasPrev || hasNext)
  // The margin strips sit beside the scroll container, not inside it, so a
  // wheel over them would otherwise scroll nothing. Hand the vertical part
  // to the article; horizontal travel still bubbles up to useSwipeNav.
  const forwardWheel = (e: ReactWheelEvent) => {
    const el = scrollRef.current
    if (!el || !e.deltaY) return
    const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? el.clientHeight : 1
    el.scrollTop += e.deltaY * unit
  }
  const progressRef = useRef<HTMLDivElement>(null)
  useReadingProgress(scrollRef, progressRef)
  const titleRef = useRef<HTMLHeadingElement>(null)
  const titleId = useId()
  const [viewMode, setViewMode] = useState<ViewMode>('full')
  // ArticleReader stays mounted across prev/next, and Full/Summary toggles
  // within the same article, so the scroll container otherwise keeps
  // whatever scrollTop it was left at. Reset on either changing.
  useEffect(() => {
    scrollRef.current?.scrollTo({ top: 0 })
  }, [article.id, viewMode])
  // The background is made `inert` while this overlay is open (App.tsx), so
  // without an explicit focus move here VO/keyboard focus is left stranded
  // on the now-inert article row. Focus lands on the *title*, not the
  // overlay container or the toolbar above it — a screen reader's forward
  // navigation starts from wherever focus is and reads on from there, so
  // focusing the container (whose first descendant in the DOM is the
  // toolbar) meant Close/Summarize/Star were announced before the
  // article itself. The toolbar is still reachable by swiping backward.
  useEffect(() => {
    titleRef.current?.focus()
  }, [article.id])
  // The article whose Summarize button was pressed, so its summary can be
  // shown the moment it arrives (via the query-cache patch in App.tsx)
  // rather than needing a second click. Keyed to the request, not to the
  // summary appearing: a cached summary also "appears" when the full
  // article loads in after opening from the list (whose rows don't carry
  // it), and that one must not replace the article (fixed 2026-11-30).
  const summaryRequestedFor = useRef<number | null>(null)

  // Always land on the full view when switching articles — a summary
  // toggled on for the previous article shouldn't carry over.
  useEffect(() => {
    setViewMode('full')
  }, [article.id])

  useEffect(() => {
    if (article.llm_summary_html && summaryRequestedFor.current === article.id) {
      summaryRequestedFor.current = null
      setViewMode('summary')
    }
  }, [article.id, article.llm_summary_html])

  return (
    <div className="reader-overlay" role="dialog" aria-modal="true" aria-labelledby={titleId}>
      <div className="reader-bar">
        {/* iOS only shows its overlay scroll indicator mid-scroll, so this
            is the always-visible "where am I" cue. */}
        <div className="reader-progress" ref={progressRef} aria-hidden="true" />
        <div className="reader-bar__left">
          <button className="icon-btn" onClick={onClose} title="Close (Esc)" aria-label="Close article">
            <Icon name="back" />
          </button>
          <span className="reader-source">{article.source_title}</span>
        </div>
        <div className="reader-bar__right">
          {llmEnabled && (
            <button
              className={`icon-btn ${summarizing ? 'icon-btn--busy' : ''} ${
                viewMode === 'summary' ? 'active' : ''
              }`}
              onClick={() => {
                if (!article.llm_summary_html) {
                  summaryRequestedFor.current = article.id
                  onSummarize()
                } else setViewMode((m) => (m === 'summary' ? 'full' : 'summary'))
              }}
              disabled={summarizing}
              title={
                summarizing
                  ? 'Summarizing…'
                  : viewMode === 'summary'
                    ? 'Show full article'
                    : 'Summarize'
              }
              aria-label={viewMode === 'summary' ? 'Show full article' : 'Summarize with AI'}
              aria-pressed={viewMode === 'summary'}
            >
              {summarizing ? <span className="spinner" /> : <Icon name="sparkles" />}
            </button>
          )}
          {chatEnabled && (
            <button
              className={`icon-btn chat-toggle ${chatOpen ? 'active' : ''}`}
              onClick={toggleChat}
              title={chatOpen ? 'Close chat (c)' : 'Ask about this article (c)'}
              aria-pressed={chatOpen}
              aria-label="Ask about this article"
            >
              <Icon name="chat" />
              {hasChat && !chatOpen && <span className="chat-toggle__dot" aria-label="has conversation" />}
            </button>
          )}
          <button
            className={`icon-btn ${article.is_starred ? 'active' : ''}`}
            onClick={onToggleStar}
            title={article.is_starred ? 'Unstar' : 'Star'}
            aria-label="Star"
            aria-pressed={article.is_starred}
          >
            <Icon name="star" filled={article.is_starred} />
          </button>
          {/* Opening an article marks it read; this undoes that (or redoes
              it) without leaving the reader. Moving on to prev/next doesn't
              re-mark it, so an article flagged here stays unread. Drawn
              like the list's unread dot — solid amber while unread, an
              outline once read — rather than as a highlighted button, which
              read as "on" for the unread state. */}
          <button
            className={`icon-btn read-toggle ${article.is_read ? '' : 'is-unread'}`}
            onClick={onToggleRead}
            title={article.is_read ? 'Mark as unread (m)' : 'Mark as read (m)'}
            aria-label={article.is_read ? 'Mark as unread' : 'Mark as read'}
          >
            <Icon name="dot" filled={!article.is_read} />
          </button>
        </div>
      </div>

      <div className="reader-main">
      <div className="reader-stage" ref={stageRef}>
        {/* Margin strips for mouse readers (hidden on touch and on windows
            too narrow to fit them beside the column; see index.css). Kept
            out of the track so they don't slide with a swipe. */}
        {hasPrev && (
          <button
            className="reader-margin-nav reader-margin-nav--prev"
            onClick={onPrev}
            onWheel={forwardWheel}
            aria-label="Previous article"
            title="Previous article (←)"
          >
            <Icon name="chevronLeft" size={30} />
          </button>
        )}
        {hasNext && (
          <button
            className="reader-margin-nav reader-margin-nav--next"
            onClick={onNext}
            onWheel={forwardWheel}
            aria-label="Next article"
            title="Next article (→)"
          >
            <Icon name="chevronRight" size={30} />
          </button>
        )}
        <div className={`reader-track ${hint === 'touch' ? 'hint-nudge' : ''}`} ref={trackRef}>
          {hasPrev && <PeekCard side="prev" item={prevItem} />}
          {hasNext && <PeekCard side="next" item={nextItem} />}
          <div className="reader-scroll" ref={scrollRef}>
            <article className="reader-article">
              <h1 id={titleId} ref={titleRef} tabIndex={-1} className="reader-article__title">
                {article.title}
              </h1>
              <div className="reader-article__meta">
                {/* Not every source has a per-article author (feed-level bylines,
                    Twitter-sourced RSS, etc. often omit it) — falling back to the
                    source's own name keeps this line from just going blank,
                    which read as a rendering bug rather than "this item has no
                    byline". */}
                {(article.author || article.source_title) && (
                  <>{article.author || article.source_title} · </>
                )}
                {fullDate(article.published_at)}
                {article.url && (
                  <>
                    {' · '}
                    <a href={article.url} target="_blank" rel="noreferrer">
                      original source
                    </a>
                  </>
                )}
              </div>

              {loading ? (
                <div className="reader-skeleton">
                  <div className="reader-skeleton__line" style={{ width: '95%' }} />
                  <div className="reader-skeleton__line" style={{ width: '88%' }} />
                  <div className="reader-skeleton__line" style={{ width: '92%' }} />
                  <div className="reader-skeleton__line" style={{ width: '60%' }} />
                </div>
              ) : viewMode === 'summary' && article.llm_summary_html ? (
                <>
                  {/* Without this the summary sat under the author's byline
                      as if it were their text. */}
                  <div className="summary-label">
                    <Icon name="sparkles" size={15} />
                    <span>AI summary</span>
                    <button className="summary-label__full" onClick={() => setViewMode('full')}>
                      Read full article
                    </button>
                  </div>
                  <div
                    className="reader-body"
                    dangerouslySetInnerHTML={{ __html: article.llm_summary_html }}
                  />
                </>
              ) : (
                <div
                  className="reader-body"
                  dangerouslySetInnerHTML={{
                    __html: withLazyImages(withApiBase(article.content_html || `<p>${article.excerpt}</p>`)),
                  }}
                />
              )}

              {(hasPrev || hasNext) && (
                <div className="reader-footer-nav">
                  {hasPrev ? (
                    <button className="icon-btn" onClick={onPrev} title="Previous article (←)" aria-label="Previous article">
                      <Icon name="chevronLeft" />
                    </button>
                  ) : (
                    <span />
                  )}
                  {hasNext && (
                    <button className="icon-btn" onClick={onNext} title="Next article (→)" aria-label="Next article">
                      <Icon name="chevronRight" />
                    </button>
                  )}
                </div>
              )}
            </article>
          </div>
        </div>
      </div>
      {chatOpen && (
        <ChatPanel
          articleId={article.id}
          articleTitle={article.title}
          autoFocus={chatFocus}
          onClose={() => setChatOpen(false)}
        />
      )}
      </div>
      {hint && (
        <div className="page-turn-hint" role="status">
          {hint === 'touch'
            ? 'Swipe to change articles'
            : hint === 'margins'
              ? 'Click the arrows beside the article, swipe, or use ← → to change articles'
              : 'Swipe or use ← → to change articles'}
        </div>
      )}
    </div>
  )
}

// What the swipe reveals beside the article: just enough of the neighbor
// (source, title, date from the already-loaded list) to show where the
// swipe goes. Rendering the whole neighbor article would put its top beside
// the middle of the current one.
function PeekCard({ side, item }: { side: 'prev' | 'next'; item: ArticleListItem | null }) {
  return (
    <div className={`reader-peek reader-peek--${side}`} aria-hidden="true" inert>
      <div className="reader-peek__inner">
        <div className="reader-peek__label">{side === 'next' ? 'Next' : 'Previous'}</div>
        {item ? (
          <>
            <div className="reader-peek__source">{item.source_title}</div>
            <div className="reader-peek__title">{item.title}</div>
            <div className="reader-peek__date">{fullDate(item.published_at)}</div>
          </>
        ) : (
          <div className="reader-peek__title reader-peek__title--loading">Loading more…</div>
        )}
      </div>
    </div>
  )
}

type HintKind = 'touch' | 'margins' | 'keys'

// First time only, like Summra's showPageTurnHintOnce: tell a touch reader
// the article swipes (label plus a nudge), or a mouse reader about the
// margins and keys. Gone after 6s or the first interaction.
// Writes scroll progress straight to the bar's transform instead of through
// state, so scrolling doesn't re-render the article body. A ResizeObserver
// on the content covers what changes scrollHeight without a scroll event:
// the body loading in, Full/Summary toggles, prev/next, late images.
function useReadingProgress(
  scrollRef: RefObject<HTMLDivElement | null>,
  barRef: RefObject<HTMLDivElement | null>,
) {
  useEffect(() => {
    const el = scrollRef.current
    const bar = barRef.current
    if (!el || !bar) return
    let frame = 0
    const update = () => {
      frame = 0
      const max = el.scrollHeight - el.clientHeight
      bar.style.opacity = max > 1 ? '1' : '0'
      const p = max > 1 ? Math.min(1, Math.max(0, el.scrollTop / max)) : 0
      bar.style.transform = `scaleX(${p})`
    }
    const schedule = () => {
      if (!frame) frame = requestAnimationFrame(update)
    }
    el.addEventListener('scroll', schedule, { passive: true })
    const ro = new ResizeObserver(schedule)
    ro.observe(el)
    if (el.firstElementChild) ro.observe(el.firstElementChild)
    update()
    return () => {
      el.removeEventListener('scroll', schedule)
      ro.disconnect()
      cancelAnimationFrame(frame)
    }
  }, [scrollRef, barRef])
}

function usePageTurnHint(
  stageRef: RefObject<HTMLDivElement | null>,
  navigable: boolean,
): HintKind | null {
  const [hint, setHint] = useState<HintKind | null>(null)
  useEffect(() => {
    if (!navigable || hint !== null) return
    const mouse = window.matchMedia('(hover: hover) and (pointer: fine)').matches
    const key = mouse ? 'reader_nav_hint_desktop' : 'reader_nav_hint_touch'
    try {
      if (localStorage.getItem(key)) return
      localStorage.setItem(key, '1')
    } catch {
      return
    }
    const wide = (stageRef.current?.clientWidth ?? 0) >= 920
    setHint(mouse ? (wide ? 'margins' : 'keys') : 'touch')
  }, [navigable, hint, stageRef])
  useEffect(() => {
    if (!hint) return
    const events = ['touchstart', 'mousedown', 'wheel', 'keydown'] as const
    const dismiss = () => setHint(null)
    const timer = window.setTimeout(dismiss, 6000)
    events.forEach((type) => document.addEventListener(type, dismiss, { capture: true, passive: true }))
    return () => {
      window.clearTimeout(timer)
      events.forEach((type) => document.removeEventListener(type, dismiss, { capture: true }))
    }
  }, [hint])
  return hint
}
