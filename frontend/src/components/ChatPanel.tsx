// Shared article assistant: Summary streams alongside the existing Chat thread.
// One thread per article per account; the server keeps it, this renders it.
// Desktop: a column docked right of the article. ≤760px: a full-screen
// overlay sized to the space above the iOS keyboard (visualViewport), so
// the input always sits right on top of it.
import { useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api, chatQueryKey, ConflictError, questionsQueryKey, type ChatThread, type SummaryProgress } from '../api'
import { CHAT_FULLSCREEN_QUERY } from '../chatLayout'
import { Icon } from './Icon'

const STARTERS = ["What's the main argument?", 'What evidence does it give?', "What's left unsaid?"]
const MAX_QUESTION = 2000

function useMediaQuery(query: string): boolean {
  const [matches, setMatches] = useState(() => window.matchMedia(query).matches)
  useEffect(() => {
    const mq = window.matchMedia(query)
    const onChange = () => setMatches(mq.matches)
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [query])
  return matches
}

/** The visible viewport: iOS shrinks visualViewport for the keyboard and
 *  may scroll it down (offsetTop) when an input takes focus.
 *
 *  Whether the keyboard is up is judged against the screen's height, not
 *  window.innerHeight: in the iOS Home Screen app innerHeight shrinks with
 *  the keyboard too, so "innerHeight minus visible height" read 0 and the
 *  home-bar spacing stayed under the input (2026-11-08). The keyboard
 *  takes ~40% of the screen; browser toolbars alone stay well under 25%. */
function useVisualViewport(active: boolean): { height: number; top: number; keyboardUp: boolean } {
  const read = () => {
    const vv = window.visualViewport
    if (!vv) return { height: window.innerHeight, top: 0, keyboardUp: false }
    const landscape = window.matchMedia('(orientation: landscape)').matches
    const screenHeight = landscape
      ? Math.min(window.screen.width, window.screen.height)
      : Math.max(window.screen.width, window.screen.height)
    return { height: vv.height, top: vv.offsetTop, keyboardUp: vv.height < screenHeight * 0.75 }
  }
  const [state, setState] = useState(read)
  useEffect(() => {
    const vv = window.visualViewport
    if (!active || !vv) return
    const update = () => setState(read())
    // The page itself never scrolls (body is overflow: hidden), but iOS
    // scrolls it anyway to bring a tapped input above the keyboard, which
    // carried the whole panel up off the top and left an empty band above
    // the keyboard (2026-11-16, from the second message on). Undo it.
    const onWindowScroll = () => {
      if (window.scrollY !== 0 || window.scrollX !== 0) window.scrollTo(0, 0)
      update()
    }
    // iOS fires its viewport events before the keyboard finishes sliding
    // in, so re-read for a moment after the input takes focus.
    let raf = 0
    const settle = () => {
      cancelAnimationFrame(raf)
      const until = performance.now() + 700
      const tick = () => {
        onWindowScroll()
        if (performance.now() < until) raf = requestAnimationFrame(tick)
      }
      raf = requestAnimationFrame(tick)
    }
    vv.addEventListener('resize', update)
    vv.addEventListener('scroll', update)
    window.addEventListener('scroll', onWindowScroll)
    document.addEventListener('focusin', settle)
    document.addEventListener('focusout', settle)
    onWindowScroll()
    return () => {
      cancelAnimationFrame(raf)
      vv.removeEventListener('resize', update)
      vv.removeEventListener('scroll', update)
      window.removeEventListener('scroll', onWindowScroll)
      document.removeEventListener('focusin', settle)
      document.removeEventListener('focusout', settle)
    }
  }, [active])
  return state
}

interface Props {
  articleId: number
  articleTitle: string
  openedQuestionId: number | null
  /** Focus the input on open (ArticleReader decides; on iOS it has already
   *  primed the keyboard during the tap — see chatLayout.ts). */
  autoFocus: boolean
  onClose: () => void
  tab: 'summary' | 'chat'
  onTabChange: (tab: 'summary' | 'chat') => void
  summaryHtml: string | null
  summaryProgress?: SummaryProgress
  onSummarize: () => void
  chatEnabled: boolean
}

export function ChatPanel({ articleId, articleTitle, openedQuestionId, autoFocus, onClose, tab, onTabChange,
  summaryHtml, summaryProgress, onSummarize, chatEnabled }: Props) {
  const panelId = useId()
  const summary = summaryHtml || summaryProgress?.html || ''
  const summaryBusy = summaryProgress?.pending ?? false
  const tabsRef = useRef<HTMLDivElement>(null)
  const qc = useQueryClient()
  const fullscreen = useMediaQuery(CHAT_FULLSCREEN_QUERY)
  const showTabs = fullscreen && chatEnabled
  const coarse = useMediaQuery('(pointer: coarse)')
  const viewport = useVisualViewport(fullscreen)
  const [pendingQuestion, setPendingQuestion] = useState<string | null>(null)
  const [streamedAnswer, setStreamedAnswer] = useState('')

  const thread = useQuery({
    queryKey: chatQueryKey(articleId),
    queryFn: () => api.getChat(articleId),
    enabled: chatEnabled || openedQuestionId !== null,
    // While the server is still answering (this panel's request, or one
    // from before a remount or a dropped connection), poll until it lands.
    refetchInterval: (q) => (!pendingQuestion && q.state.data?.pending ? 1500 : false),
    // The cached copy (from the 💬 dot's prefetch) can predate a question
    // sent before the panel was closed and reopened.
    refetchOnMount: 'always',
  })
  const messages = thread.data?.messages ?? []
  const lastMessageId = thread.data ? (thread.data.messages.at(-1)?.id ?? 0) : undefined
  const serverPending = thread.data?.pending ?? null

  const [draft, setDraft] = useState('')
  const [error, setError] = useState<{ message: string; question: string } | null>(null)
  const panelRef = useRef<HTMLElement>(null)
  const threadRef = useRef<HTMLDivElement>(null)
  const inputRef = useRef<HTMLTextAreaElement>(null)
  const pendingJump = useRef(openedQuestionId)
  const followAnswer = useRef(openedQuestionId === null)
  const lastObservedMessageId = useRef<number | undefined>(undefined)

  useEffect(() => {
    if (lastMessageId === undefined) return
    if (lastObservedMessageId.current !== undefined && lastMessageId > lastObservedMessageId.current) {
      void qc.invalidateQueries({ queryKey: questionsQueryKey })
    }
    lastObservedMessageId.current = lastMessageId
  }, [lastMessageId, qc])

  const send = useMutation({
    mutationFn: (question: string) => api.sendChat(articleId, question, setStreamedAnswer),
    onMutate: (question) => {
      setPendingQuestion(question)
      setStreamedAnswer('')
      setError(null)
      setDraft('')
      return { lastMessageId }
    },
    onSuccess: async ({ messages: saved }) => {
      const key = chatQueryKey(articleId)
      await qc.cancelQueries({ queryKey: key })
      setPendingQuestion(null)
      setStreamedAnswer('')
      qc.setQueryData<ChatThread>(key, current => current && ({
        messages: [...current.messages, ...saved.filter(message => !current.messages.some(m => m.id === message.id))],
        pending: null,
        pending_html: '',
        failed: null,
      }))
      void qc.invalidateQueries({ queryKey: key })
      void qc.invalidateQueries({ queryKey: questionsQueryKey })
    },
    onError: async (err, question, ctx) => {
      // The response may be lost while the server keeps going (the phone
      // slept mid-request), or the turn may already be saved. Look before
      // offering Retry, so the same question isn't asked twice.
      const fresh = await thread.refetch()
      setPendingQuestion(null)
      const rejected = err instanceof ConflictError
      if (!rejected && fresh.data?.pending === question) {
        setStreamedAnswer('')
        return // still answering: the poll shows it
      }
      if (!rejected && fresh.data?.messages.some(m =>
        m.role === 'user' && m.id > (ctx?.lastMessageId ?? Infinity) && m.body === question,
      )) {
        setStreamedAnswer('')
        void qc.invalidateQueries({ queryKey: questionsQueryKey })
        return // it landed
      }
      setError({ message: err instanceof Error ? err.message : 'Something went wrong', question })
      setDraft((d) => d || question)
    },
  })
  const busy = send.isPending || serverPending !== null
  const canAsk = chatEnabled && thread.isFetchedAfterMount && !!thread.data
  const shownPending = pendingQuestion ?? serverPending
  const failed = shownPending ? null : thread.data?.failed
  const shownError = error ?? (failed && { message: failed.error, question: failed.question })
  const serverPartial = shownPending && shownPending === serverPending ? thread.data?.pending_html : undefined
  const recoveredPartial = shownError?.question === failed?.question ? failed?.answer_html : undefined
  const partial = (shownPending && error ? '' : streamedAnswer) || serverPartial || recoveredPartial || ''
  const unfinishedQuestion = shownPending ?? shownError?.question

  const ask = (text: string) => {
    const question = text.trim()
    if (!canAsk || !question || question.length > MAX_QUESTION || busy) return
    followAnswer.current = true
    send.mutate(question)
  }

  // Open history links at the selected question. A follow-up scrolls to
  // the new exchange, as it does when opening chat from the toolbar.
  useLayoutEffect(() => {
    const el = threadRef.current
    if (!el || tab !== 'chat') return
    if (openedQuestionId !== null) {
      const target = pendingJump.current === null ? null
        : el.querySelector<HTMLElement>(`[data-question-id="${pendingJump.current}"]`)
      if (target) {
        pendingJump.current = null
        el.scrollTop += target.getBoundingClientRect().top - el.getBoundingClientRect().top - 28
        target.focus({ preventScroll: true })
        return
      }
    }
    if (followAnswer.current) el.scrollTop = el.scrollHeight
  }, [messages.length, shownPending, partial, shownError?.message, tab, openedQuestionId, fullscreen])

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    // Desktop: Enter sends, Shift+Enter breaks the line. Touch keyboards
    // keep Enter as a newline; the send button sends.
    if (e.key === 'Enter' && !e.shiftKey && !coarse && !e.nativeEvent.isComposing) {
      e.preventDefault()
      ask(draft)
    }
  }

  useEffect(() => {
    if (autoFocus && tab === 'chat') inputRef.current?.focus({ preventScroll: true })
  }, [autoFocus, tab])

  useEffect(() => {
    const trigger = document.activeElement as HTMLElement | null
    return () => { if (trigger?.isConnected) trigger.focus({ preventScroll: true }) }
  }, [])

  useEffect(() => {
    if (tab === 'chat' && openedQuestionId !== null) {
      if (!threadRef.current?.contains(document.activeElement)) {
        threadRef.current?.focus({ preventScroll: true })
      }
      return
    }
    if (tab === 'summary' || !autoFocus) {
      const target = showTabs
        ? tabsRef.current?.querySelector<HTMLElement>('[aria-selected="true"]')
        : panelRef.current?.querySelector<HTMLElement>('.chat-panel__thread:not([hidden])')
      target?.focus({ preventScroll: true })
    }
  }, [tab, autoFocus, showTabs, openedQuestionId])

  // Fullscreen assistant owns keyboard navigation until Done/Escape closes it.
  useEffect(() => {
    const panel = panelRef.current
    if (!fullscreen || !panel) return
    const trap = (event: globalThis.KeyboardEvent) => {
      if (event.key !== 'Tab') return
      const controls = [...panel.querySelectorAll<HTMLElement>('button:not(:disabled), textarea, [tabindex="0"]')]
        .filter(el => el.getClientRects().length > 0)
      const first = controls[0]
      const last = controls[controls.length - 1]
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault()
        last?.focus()
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault()
        first?.focus()
      }
    }
    panel.addEventListener('keydown', trap)
    return () => panel.removeEventListener('keydown', trap)
  }, [fullscreen])

  // Full screen: a drag anywhere on the chat moves only the conversation.
  // Left alone, iOS hands a drag the thread can't take (it's at its top or
  // bottom, or the finger is on the header or composer) to the article
  // behind, or pans the whole visible area while the keyboard is up, and
  // the panel jumps to follow. The input keeps its own touches, so moving
  // the cursor and scrolling a long question still work.
  useEffect(() => {
    const panel = panelRef.current
    if (!fullscreen || !panel) return
    let lastY = 0
    let startY = 0
    const onStart = (e: TouchEvent) => {
      lastY = startY = e.touches[0]?.clientY ?? 0
    }
    // A tap on the input while it's not focused: focus it ourselves
    // without scrolling, as on open. iOS's own focus scrolls the page to
    // reveal the input, which is what threw the panel off-screen.
    const onEnd = (e: TouchEvent) => {
      const input = inputRef.current
      if (!input || document.activeElement === input) return
      if (!input.contains(e.target as Node) || e.changedTouches.length !== 1) return
      if (Math.abs((e.changedTouches[0]?.clientY ?? startY) - startY) > 10) return // a drag, not a tap
      e.preventDefault()
      input.focus({ preventScroll: true })
    }
    const onMove = (e: TouchEvent) => {
      const target = e.target as Node
      if (inputRef.current?.contains(target)) return
      const y = e.touches[0]?.clientY ?? lastY
      const dy = y - lastY
      lastY = y
      const thread = threadRef.current
      if (!thread || !thread.contains(target)) {
        e.preventDefault()
        return
      }
      const atTop = thread.scrollTop <= 0
      const atBottom = thread.scrollTop + thread.clientHeight >= thread.scrollHeight - 1
      if ((dy > 0 && atTop) || (dy < 0 && atBottom)) e.preventDefault()
    }
    panel.addEventListener('touchstart', onStart, { passive: true })
    panel.addEventListener('touchmove', onMove, { passive: false })
    panel.addEventListener('touchend', onEnd, { passive: false })
    return () => {
      panel.removeEventListener('touchstart', onStart)
      panel.removeEventListener('touchmove', onMove)
      panel.removeEventListener('touchend', onEnd)
    }
  }, [fullscreen])

  const panelStyle = fullscreen
    ? { top: `${viewport.top}px`, height: `${Math.round(viewport.height)}px` }
    : undefined
  const keyboardUp = fullscreen && viewport.keyboardUp

  const empty = messages.length === 0 && !shownPending

  return (
    <aside
      ref={panelRef}
      id={`reader-assistant-${articleId}`}
      className={`chat-panel ${fullscreen ? 'chat-panel--full' : ''} ${keyboardUp ? 'chat-panel--keyboard' : ''}`}
      style={panelStyle}
      role={fullscreen ? 'dialog' : undefined}
      aria-modal={fullscreen ? true : undefined}
      aria-label="Article assistant"
    >
      {fullscreen && (
        <div className="chat-panel__head">
          <button className="chat-panel__done" onClick={onClose}>Done</button>
          <span className="chat-panel__title">{articleTitle}</span>
          {showTabs && <div className="assistant-tabs" role="tablist" aria-label="Article assistance" ref={tabsRef}>
            {(['summary', 'chat'] as const).map(t => (
              <button key={t} id={`${panelId}-${t}-tab`} role="tab"
                aria-selected={tab === t} aria-controls={`${panelId}-${t}`} tabIndex={tab === t ? 0 : -1}
                onClick={() => { if (tab !== t) onTabChange(t) }}
                onKeyDown={e => {
                  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return
                  e.preventDefault()
                  const next = e.key === 'Home' ? 'summary' : e.key === 'End' ? 'chat' : t === 'summary' ? 'chat' : 'summary'
                  onTabChange(next)
                  tabsRef.current?.querySelector<HTMLButtonElement>(`[id="${panelId}-${next}-tab"]`)?.focus()
                }}>
                <Icon name={t === 'summary' ? 'sparkles' : 'chat'} size={16} />
                {t === 'summary' ? 'Summary' : 'Chat'}
              </button>
            ))}
          </div>}
        </div>
      )}

      <div className="chat-panel__thread summary-panel" hidden={tab !== 'summary'}
        id={`${panelId}-summary`} role={showTabs ? 'tabpanel' : 'region'}
        aria-labelledby={showTabs ? `${panelId}-summary-tab` : undefined}
        aria-label={showTabs ? undefined : 'AI summary'} tabIndex={0}>
        <div className="summary-panel__label">AI summary · Based on this article</div>
        {summary && <div className="reader-body chat-msg--answer" dangerouslySetInnerHTML={{ __html: summary }} />}
        {(summaryBusy || (!summary && !summaryProgress?.error)) && (
          <div className="chat-panel__status" role="status"><span className="spinner" />
            {summary ? 'Writing summary…' : 'Preparing summary…'}
          </div>
        )}
        {summaryProgress?.error && !summaryHtml && (
          <div className="chat-panel__error" role="alert">
            {summaryProgress.error}
            <button className="chat-panel__link" onClick={onSummarize}>Retry summary</button>
          </div>
        )}
        {summary && !summaryBusy && !summaryProgress?.error && chatEnabled && (
          <button className="summary-panel__followup" onClick={() => onTabChange('chat')}>
            Ask a follow-up <Icon name="chevronRight" size={16} />
          </button>
        )}
      </div>

      <div className="chat-panel__thread" ref={threadRef} hidden={tab !== 'chat'}
        onScroll={(e) => {
          const el = e.currentTarget
          followAnswer.current = el.scrollHeight - el.scrollTop - el.clientHeight < 48
        }}
        id={`${panelId}-chat`} role={showTabs ? 'tabpanel' : 'region'}
        aria-labelledby={showTabs ? `${panelId}-chat-tab` : undefined}
        aria-label={showTabs ? undefined : 'Article chat'} tabIndex={0}>
        {thread.isLoading ? (
          <div className="chat-panel__status">Loading…</div>
        ) : thread.isError && !thread.data ? (
          <div className="chat-panel__error" role="alert">
            Couldn't load this conversation.{' '}
            <button className="chat-panel__link" onClick={() => thread.refetch()}>Retry</button>
          </div>
        ) : empty && chatEnabled ? (
          <div className="chat-panel__starters">
            <p className="chat-panel__intro">Explore this article</p>
            {STARTERS.map((s) => (
              <button key={s} className="chat-panel__starter" disabled={!canAsk || busy} onClick={() => ask(s)}>
                {s}
              </button>
            ))}
          </div>
        ) : (
          messages.map((m) =>
            m.role === 'user' ? (
              <div key={m.id} className="chat-msg chat-msg--user" data-question-id={m.id}
                tabIndex={m.id === openedQuestionId ? -1 : undefined}>
                {m.body}
              </div>
            ) : (
              <div
                key={m.id}
                className="chat-msg chat-msg--answer reader-body"
                dangerouslySetInnerHTML={{ __html: m.body }}
              />
            ),
          )
        )}
        {unfinishedQuestion && (
          <>
            <div className="chat-msg chat-msg--user">{unfinishedQuestion}</div>
            {partial && (
              <div className="chat-msg chat-msg--answer reader-body" dangerouslySetInnerHTML={{ __html: partial }} />
            )}
            {shownPending && (
              <div className="chat-panel__status" role="status">
                <span className="spinner" /> {partial ? 'Writing…' : 'Thinking…'}
              </div>
            )}
          </>
        )}
        {shownError && (
          <div className="chat-panel__error" role="alert">
            {shownError.message}{' '}
            <button className="chat-panel__link" onClick={() => ask(shownError.question)} disabled={!canAsk || busy}>
              Retry
            </button>
          </div>
        )}
      </div>

      <form
        className="chat-panel__composer"
        hidden={tab !== 'chat' || !chatEnabled}
        onSubmit={(e) => {
          e.preventDefault()
          ask(draft)
        }}
      >
        <textarea
          ref={inputRef}
          className="chat-panel__input"
          rows={1}
          value={draft}
          maxLength={MAX_QUESTION}
          placeholder={messages.length ? 'Ask a follow-up…' : 'Ask about this article…'}
          aria-label={messages.length ? 'Ask a follow-up' : 'Ask about this article'}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={onKeyDown}
        />
        <button
          type="submit"
          className="chat-panel__send"
          disabled={!canAsk || busy || !draft.trim()}
          aria-label="Send"
          title={coarse ? 'Send message' : 'Send message (Enter)'}
        >
          {busy ? <span className="spinner" /> : <Icon name="arrowUp" size={20} />}
        </button>
      </form>
    </aside>
  )
}
