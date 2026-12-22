import {
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
  type RefObject,
  type WheelEvent as ReactWheelEvent,
} from 'react'
import { skipToken, useQuery } from '@tanstack/react-query'
import { API_BASE, api, chatQueryKey, summaryProgressKey, type SummaryProgress, type Article, type ArticleListItem } from '../api'
import { useSwipeNav } from '../useSwipeNav'
import { ChatPanel } from './ChatPanel'
import { CHAT_FULLSCREEN_QUERY, primeKeyboard } from '../chatLayout'
import { Icon } from './Icon'

interface Props {
  article: Article
  openedQuestionId: number | null
  loading: boolean
  onClose: () => void
  onToggleStar: () => void
  onToggleRead: () => void
  onSummarize: () => void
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
  // Under a day old: show the same relative age the article list shows
  // (same rounding as ArticleList's timeAgo), so "6h" there reads "6h ago"
  // here instead of a vaguer "Today".
  const diffMin = Math.round((Date.now() - d.getTime()) / 60000)
  if (diffMin < 1) return 'Just now'
  if (diffMin < 60) return `${diffMin}m ago`
  const diffHr = Math.round(diffMin / 60)
  if (diffHr < 24) return `${diffHr}h ago`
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

const EMOJI_IMG_SRC_RE =
  /s\.w\.org(?:\/|%2f)images(?:\/|%2f)core(?:\/|%2f)emoji(?:\/|%2f)|twemoji\.maxcdn\.com(?:\/|%2f)|(?:\/|%2f)twemoji(?:[@/]|%40|%2f)|abs\.twimg\.com(?:\/|%2f)emoji(?:\/|%2f)|github\.githubassets\.com(?:\/|%2f)images(?:\/|%2f)icons(?:\/|%2f)emoji(?:\/|%2f)unicode(?:\/|%2f)/i
const EMOJI_IMG_TAG_RE = /(<span>\s*)?(<img\b[^>]*>)(\s*<\/span>)?/gi
const IMG_SRC_ATTR_RE = /\bsrc="([^"]*)"/i
const IMG_ALT_ATTR_RE = /\balt="([^"]*)"/i
const NO_TRAILING_SPACE_BEFORE_RE = /[\s<.,!?:;)\]}>。，！？：；）】》]/

// Rows ingested before 2026-12-05 kept WordPress wp-smiley / Twemoji 72x72
// PNGs as bare <img> tags (which render as block figures). Restore them to
// their inline Unicode `alt` text at render time so older/archived rows render
// cleanly without a DB migration.
function withInlineEmojis(html: string): string {
  if (!EMOJI_IMG_SRC_RE.test(html)) return html
  return html.replace(
    EMOJI_IMG_TAG_RE,
    (match, openSpan: string | undefined, imgTag: string, closeSpan: string | undefined, offset: number) => {
      const src = IMG_SRC_ATTR_RE.exec(imgTag)?.[1] ?? ''
      if (!EMOJI_IMG_SRC_RE.test(src)) return match
      const alt = (IMG_ALT_ATTR_RE.exec(imgTag)?.[1] ?? '').trim()
      if (!alt || alt.length > 20 || (alt.startsWith(':') && alt.endsWith(':')) || /[<>]/.test(alt)) {
        return match
      }
      if (openSpan && closeSpan) {
        const nextChar = html[offset + match.length] ?? ''
        const space = nextChar && !NO_TRAILING_SPACE_BEFORE_RE.test(nextChar) ? ' ' : ''
        return `${alt}${space}`
      }
      return `${openSpan ?? ''}${alt}${closeSpan ?? ''}`
    },
  )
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
  openedQuestionId,
  loading,
  onClose,
  onToggleStar,
  onToggleRead,
  onSummarize,
  llmEnabled,
  chatEnabled,
  onPrev,
  onNext,
  hasPrev,
  hasNext,
  prevItem,
  nextItem,
}: Props) {
  // The assistant belongs to the article it was opened on: moving to
  // another article closes it.
  const [chatOpen, setChatOpen] = useState(openedQuestionId !== null)
  const [questionTarget, setQuestionTarget] = useState(openedQuestionId)
  const titleRef = useRef<HTMLHeadingElement>(null)
  const [panelTab, setPanelTab] = useState<'summary' | 'chat'>('chat')
  const summaryProgress = useQuery<SummaryProgress>({ queryKey: summaryProgressKey(article.id), queryFn: skipToken })
  const summarizing = summaryProgress.data?.pending ?? false
  const hasSummary = Boolean(article.llm_summary_html || article.llm_summary_at)
  const summaryOpen = chatOpen && panelTab === 'summary'
  const chatPanelOpen = chatOpen && panelTab === 'chat'
  const openSummary = () => {
    if (loading) return
    setQuestionTarget(null)
    setPanelTab('summary')
    setChatFocus(false)
    setChatOpen(true)
    if (!article.llm_summary_html && !summarizing && !summaryProgress.data?.error) onSummarize()
  }
  const chatOpenRef = useRef(chatOpen)
  chatOpenRef.current = chatOpen
  const [chatFor, setChatFor] = useState(article.id)
  if (chatFor !== article.id) {
    setChatFor(article.id)
    setChatOpen(false)
    setQuestionTarget(null)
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
  const closeAssistant = useCallback(() => {
    setChatOpen(false)
    setQuestionTarget(null)
    if (openedQuestionId !== null) requestAnimationFrame(() => titleRef.current?.focus({ preventScroll: true }))
  }, [openedQuestionId])
  const toggleChat = () => {
    if (chatOpenRef.current && panelTab === 'chat') {
      closeAssistant()
      return
    }
    if (loading) return
    const fullscreen = window.matchMedia(CHAT_FULLSCREEN_QUERY).matches
    const focus = !fullscreen || !hasChat
    if (focus && fullscreen) primeKeyboard()
    setPanelTab('chat')
    setChatFocus(focus)
    setChatOpen(true)
  }
  const toggleChatRef = useRef(toggleChat)
  toggleChatRef.current = toggleChat

  // The article image open in the full-screen viewer, if any. While it is
  // open the viewer owns the keyboard (Esc closes it, not the article).
  const [viewing, setViewing] = useState<ViewedImage | null>(null)
  const viewingRef = useRef(viewing)
  viewingRef.current = viewing
  const [viewingFor, setViewingFor] = useState(article.id)
  if (viewingFor !== article.id) {
    setViewingFor(article.id)
    setViewing(null)
  }
  const openImage = (e: ReactMouseEvent) => {
    const img = (e.target as Element).closest('.reader-body img')
    if (!(img instanceof HTMLImageElement) || img.classList.contains('icon')) return
    // Spacers, tracking pixels and images still loading aren't worth a viewer.
    if (img.clientWidth < 64 || !img.naturalWidth) return
    // An image that links to an article or page keeps its link; one that
    // links to (a bigger copy of) itself, as Substack's do, opens here.
    const link = img.closest('a')
    if (link && !isImageLink(link.href)) return
    e.preventDefault()
    setViewing({ src: img.currentSrc || img.src, alt: img.alt, width: img.naturalWidth, height: img.naturalHeight })
  }

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (e.defaultPrevented || viewingRef.current) return
      const target = e.target as HTMLElement | null
      if (target && (target.tagName === 'TEXTAREA' || target.tagName === 'INPUT' || target.isContentEditable)) {
        // Typing in the chat box: only Esc means something here — close chat.
        if (e.key === 'Escape') closeAssistant()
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
        if (chatOpenRef.current) closeAssistant()
        else onClose()
      }
      else if (e.key === 'ArrowLeft' && hasPrev) onPrev()
      else if (e.key === 'ArrowRight' && hasNext) onNext()
      else if (e.key === 'm' && !e.metaKey && !e.ctrlKey && !e.altKey) onToggleRead()
    }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  }, [onClose, onPrev, onNext, onToggleRead, hasPrev, hasNext, chatEnabled, closeAssistant])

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
  const titleId = useId()
  // Opening AI assistance never changes the article's reading position.
  useEffect(() => {
    scrollRef.current?.scrollTo({ top: 0 })
  }, [article.id])
  // The background is made `inert` while this overlay is open (App.tsx), so
  // without an explicit focus move here VO/keyboard focus is left stranded
  // on the now-inert article row. Focus lands on the *title*, not the
  // overlay container or the toolbar above it — a screen reader's forward
  // navigation starts from wherever focus is and reads on from there, so
  // focusing the container (whose first descendant in the DOM is the
  // toolbar) meant Close/Summarize/Star were announced before the
  // article itself. The toolbar is still reachable by swiping backward.
  useEffect(() => {
    if (openedQuestionId === null) titleRef.current?.focus()
  }, [article.id, openedQuestionId])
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
              className={`icon-btn assistant-toggle ${summarizing ? 'icon-btn--busy' : ''} ${summaryOpen ? 'active' : ''}`}
              onClick={() => summaryOpen ? setChatOpen(false) : openSummary()}
              disabled={loading}
              title={summaryOpen ? 'Close summary' : 'Show AI summary'}
              aria-label="AI summary"
              aria-controls={`reader-assistant-${article.id}`}
              aria-expanded={summaryOpen}
              aria-pressed={summaryOpen}
            >
              {summarizing ? <span className="spinner" /> : <Icon name="sparkles" />}
              {hasSummary && !summarizing && !summaryOpen && (
                <span className="assistant-toggle__dot" aria-label="has summary" />
              )}
            </button>
          )}
          {chatEnabled && (
            <button
              className={`icon-btn assistant-toggle ${chatPanelOpen ? 'active' : ''}`}
              onClick={toggleChat}
              disabled={loading}
              title={chatPanelOpen ? 'Close chat (c)' : 'Ask about this article (c)'}
              aria-pressed={chatPanelOpen}
              aria-label="Ask about this article"
              aria-controls={`reader-assistant-${article.id}`}
              aria-expanded={chatPanelOpen}
            >
              <Icon name="chat" />
              {hasChat && !chatPanelOpen && (
                <span className="assistant-toggle__dot" aria-label="has conversation" />
              )}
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
            <article className="reader-article" onClick={openImage}>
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
              ) : (
                <div
                  className="reader-body"
                  dangerouslySetInnerHTML={{
                    __html: withLazyImages(
                      withApiBase(withInlineEmojis(article.content_html || `<p>${article.excerpt}</p>`)),
                    ),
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
          key={article.id}
          articleId={article.id}
          openedQuestionId={questionTarget}
          tab={panelTab}
          onFollowUp={() => {
            setPanelTab('chat')
            setChatFocus(false)
          }}
          summaryHtml={article.llm_summary_html}
          summaryProgress={summaryProgress.data}
          onSummarize={onSummarize}
          chatEnabled={chatEnabled}
          articleTitle={article.title}
          autoFocus={chatFocus}
          onClose={closeAssistant}
        />
      )}
      </div>
      {viewing && <ImageViewer image={viewing} onClose={() => setViewing(null)} />}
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

interface ViewedImage {
  src: string
  alt: string
  width: number
  height: number
}

function isImageLink(href: string): boolean {
  try {
    const url = new URL(href)
    return /\.(avif|gif|jpe?g|png|svg|webp)$/i.test(url.pathname) || url.hostname.endsWith('substackcdn.com')
  } catch {
    return false
  }
}

interface View {
  scale: number
  x: number
  y: number
}

const TAP_SLOP = 6

// The image's laid-out scale at zoom 1: fitted inside the window with a
// margin, never enlarged past its own pixels.
function fitScale(image: ViewedImage, w: number, h: number): number {
  return Math.min(1, (w * 0.94) / image.width, (h * 0.88) / image.height)
}

function fittedView(image: ViewedImage, w: number, h: number): View {
  const fit = fitScale(image, w, h)
  return { scale: 1, x: (w - image.width * fit) / 2, y: (h - image.height * fit) / 2 }
}

// Full-screen look at one article image: fitted to the window first, then
// zoomed by tap/click (to the point tapped), pinch, wheel or trackpad pinch,
// and panned by dragging. Tapping outside the image, the close button or Esc
// closes it. Kept outside .reader-stage so its gestures never reach the
// swipe-to-change-article handlers.
function ImageViewer({ image, onClose }: { image: ViewedImage; onClose: () => void }) {
  const stageRef = useRef<HTMLDivElement>(null)
  const closeRef = useRef<HTMLButtonElement>(null)
  const [size, setSize] = useState({ w: window.innerWidth, h: window.innerHeight })
  const fit = fitScale(image, size.w, size.h)
  const baseW = image.width * fit
  const baseH = image.height * fit
  // At least 4x, and at least twice the image's own pixel size, so a
  // detailed drawing shrunk to fit can still be read up close.
  const maxScale = Math.max(4, 2 / fit)
  const [view, setView] = useState<View>(() => fittedView(image, size.w, size.h))
  const viewRef = useRef(view)
  viewRef.current = view
  const [animate, setAnimate] = useState(false)

  // Keep the image covering the window or centred in it, never dragged off.
  const clamp = (v: View): View => {
    const scale = Math.min(maxScale, Math.max(1, v.scale))
    const w = baseW * scale
    const h = baseH * scale
    const x = w <= size.w ? (size.w - w) / 2 : Math.min(0, Math.max(size.w - w, v.x))
    const y = h <= size.h ? (size.h - h) / 2 : Math.min(0, Math.max(size.h - h, v.y))
    return { scale, x, y }
  }
  // Scale by `factor` keeping the point (px, py) under the same pixel.
  const zoomAt = (v: View, factor: number, px: number, py: number): View => {
    const scale = Math.min(maxScale, Math.max(1, v.scale * factor))
    const k = scale / v.scale
    return { scale, x: px - (px - v.x) * k, y: py - (py - v.y) * k }
  }
  const clampRef = useRef(clamp)
  clampRef.current = clamp
  const zoomAtRef = useRef(zoomAt)
  zoomAtRef.current = zoomAt

  // A new window size changes the fit, so start over from it.
  useEffect(() => {
    const onResize = () => {
      const w = window.innerWidth
      const h = window.innerHeight
      setSize({ w, h })
      setAnimate(false)
      setView(fittedView(image, w, h))
    }
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [image])

  // Focus moves into the viewer and back to where it was on close.
  useEffect(() => {
    const before = document.activeElement as HTMLElement | null
    closeRef.current?.focus()
    return () => before?.focus?.()
  }, [])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
      else if (e.key === '+' || e.key === '=' || e.key === '-') {
        const factor = e.key === '-' ? 1 / 1.5 : 1.5
        setAnimate(true)
        setView((v) => clampRef.current(zoomAtRef.current(v, factor, window.innerWidth / 2, window.innerHeight / 2)))
      } else if (e.key === '0') {
        setAnimate(true)
        setView((v) => clampRef.current({ ...v, scale: 1 }))
      } else return
      e.preventDefault()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  // Wheel and trackpad pinch (which arrives as ctrl+wheel). Native listener:
  // React's onWheel is passive and can't stop the page behind from scrolling.
  useEffect(() => {
    const el = stageRef.current
    if (!el) return
    const onWheel = (e: WheelEvent) => {
      e.preventDefault()
      const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? window.innerHeight : 1
      const factor = Math.exp(-e.deltaY * unit * (e.ctrlKey ? 0.01 : 0.0015))
      setAnimate(false)
      setView((v) => clampRef.current(zoomAtRef.current(v, factor, e.clientX, e.clientY)))
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  }, [])

  // Pointer gestures: one pointer drags (when zoomed) or taps; two pinch.
  const pointers = useRef(new Map<number, { x: number; y: number }>())
  const gesture = useRef({ moved: false, multi: false, startX: 0, startY: 0 })
  const onPointerDown = (e: ReactPointerEvent) => {
    if ((e.target as Element).closest('.image-viewer__close')) return
    e.currentTarget.setPointerCapture(e.pointerId)
    pointers.current.set(e.pointerId, { x: e.clientX, y: e.clientY })
    if (pointers.current.size === 1) {
      gesture.current = { moved: false, multi: false, startX: e.clientX, startY: e.clientY }
    } else gesture.current.multi = true
    setAnimate(false)
  }
  const onPointerMove = (e: ReactPointerEvent) => {
    const prev = pointers.current.get(e.pointerId)
    if (!prev) return
    const g = gesture.current
    if (Math.hypot(e.clientX - g.startX, e.clientY - g.startY) > TAP_SLOP) g.moved = true
    const pts = [...pointers.current.entries()]
    if (pts.length >= 2) {
      const [a, b] = pts
      const other = a[0] === e.pointerId ? b[1] : a[1]
      const before = Math.hypot(prev.x - other.x, prev.y - other.y)
      const after = Math.hypot(e.clientX - other.x, e.clientY - other.y)
      const mx = (e.clientX + other.x) / 2
      const my = (e.clientY + other.y) / 2
      const dx = (e.clientX - prev.x) / 2
      const dy = (e.clientY - prev.y) / 2
      setView((v) => {
        const z = before > 0 ? zoomAt(v, after / before, mx, my) : v
        return clamp({ ...z, x: z.x + dx, y: z.y + dy })
      })
    } else if (g.moved) {
      const dx = e.clientX - prev.x
      const dy = e.clientY - prev.y
      setView((v) => clamp({ ...v, x: v.x + dx, y: v.y + dy }))
    }
    pointers.current.set(e.pointerId, { x: e.clientX, y: e.clientY })
  }
  const onPointerUp = (e: ReactPointerEvent) => {
    if (!pointers.current.delete(e.pointerId)) return
    const g = gesture.current
    if (pointers.current.size > 0 || g.moved || g.multi || e.type === 'pointercancel') return
    const v = viewRef.current
    const onImage =
      e.clientX >= v.x && e.clientX <= v.x + baseW * v.scale && e.clientY >= v.y && e.clientY <= v.y + baseH * v.scale
    if (!onImage) {
      onClose()
      return
    }
    setAnimate(true)
    if (v.scale > 1.01) setView(clamp({ ...v, scale: 1 }))
    else {
      // Tap zooms to the image's own pixels where that's a real gain,
      // otherwise 2.5x, centred on the spot tapped.
      const target = Math.max(2.5, 1 / fit)
      setView(clamp(zoomAt(v, target, e.clientX, e.clientY)))
    }
  }

  const zoomed = view.scale > 1.01
  return (
    <div
      className={`image-viewer ${zoomed ? 'is-zoomed' : ''}`}
      role="dialog"
      aria-modal="true"
      aria-label={image.alt ? `Image: ${image.alt}` : 'Image viewer'}
      ref={stageRef}
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={onPointerUp}
      onPointerCancel={onPointerUp}
    >
      <img
        className={`image-viewer__img ${animate ? 'is-animating' : ''}`}
        src={image.src}
        alt={image.alt}
        draggable={false}
        style={{
          width: baseW,
          height: baseH,
          transform: `translate(${view.x}px, ${view.y}px) scale(${view.scale})`,
        }}
      />
      <button
        ref={closeRef}
        className="icon-btn image-viewer__close"
        onClick={onClose}
        aria-label="Close image"
        title="Close (Esc)"
      >
        <Icon name="close" />
      </button>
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
