import {
  Fragment,
  useEffect,
  useRef,
  useState,
  type FormEvent,
  type ReactNode,
} from 'react'
import {
  AlertTriangle,
  Check,
  Copy,
  PhoneCall,
  Square,
  Trash2,
} from 'lucide-react'
import type {
  EmergencyPayload,
  LiveChatMessage,
  SSEEvent,
  ToolTrace,
} from '../types'
import { ApiError, chatUrl, clearChatHistory, getChatHistory, streamPostSSE } from '../lib/api'
import { copyText } from '../lib/format'

interface Props {
  memberId: string
  firstName: string
  /** Question handed off from Overview / doctor-question clicks — sent once. */
  autoQuestion: string | null
  /** Called once the handoff question has been dispatched (clears it upstream). */
  onAutoQuestionHandled?: () => void
}

const SUGGESTIONS = [
  'Summarize my latest lab results in plain English',
  'Is my HbA1c trending in the right direction?',
  'What should I ask my doctor at the next visit?',
  'Explain my current medications and what they are for',
]

const TIER_LABEL: Record<string, string> = {
  primary: 'MedGemma 2 · Primary',
  secondary: 'MedGemma 2 · Secondary',
  chat_fallback: 'MedPsy-4B · chat fallback',
  fallback: 'Ollama · Local fallback',
}

// ---------------------------------------------------------------------------
// Safe lightweight Markdown renderer (no dangerouslySetInnerHTML)
// Supports: # headings, **bold**, `inline code`, - bullets (incl. indented),
// 1. numbered lists, ``` fenced code blocks, | pipe tables |.
// ---------------------------------------------------------------------------

function renderInline(text: string, keyBase: string): ReactNode[] {
  const parts = text.split(/(\*\*.+?\*\*|`[^`]+`)/g)
  return parts.map((part, i) => {
    const key = `${keyBase}-${i}`
    if (part.startsWith('**') && part.endsWith('**') && part.length > 4) {
      return <strong key={key}>{part.slice(2, -2)}</strong>
    }
    if (part.startsWith('`') && part.endsWith('`') && part.length > 2) {
      return (
        <code key={key} className="rounded bg-raised px-1 py-0.5 font-mono text-[0.85em]">
          {part.slice(1, -1)}
        </code>
      )
    }
    return <Fragment key={key}>{part}</Fragment>
  })
}

function Markdown({ text }: { text: string }) {
  const nodes: ReactNode[] = []
  let paragraph: string[] = []
  let list: { ordered: boolean; items: string[] } | null = null
  let fence: string[] | null = null
  let tableRows: string[] | null = null

  const flushParagraph = () => {
    if (paragraph.length === 0) return
    nodes.push(
      <p key={`p-${nodes.length}`} className="my-1.5 leading-relaxed">
        {renderInline(paragraph.join(' '), `p${nodes.length}`)}
      </p>,
    )
    paragraph = []
  }
  const flushList = () => {
    if (!list) return
    const items = list.items.map((item, i) => (
      <li key={`li-${i}`} className="leading-relaxed">
        {renderInline(item, `li-${nodes.length}-${i}`)}
      </li>
    ))
    nodes.push(
      list.ordered ? (
        <ol key={`ol-${nodes.length}`} className="my-1.5 list-decimal space-y-1 pl-5">
          {items}
        </ol>
      ) : (
        <ul key={`ul-${nodes.length}`} className="my-1.5 list-disc space-y-1 pl-5">
          {items}
        </ul>
      ),
    )
    list = null
  }
  const flushFence = () => {
    if (!fence) return
    nodes.push(
      <pre
        key={`pre-${nodes.length}`}
        className="my-1.5 overflow-x-auto rounded-lg bg-raised p-3 font-mono text-[13px] leading-relaxed"
      >
        <code>{fence.join('\n')}</code>
      </pre>,
    )
    fence = null
  }
  const flushTable = () => {
    if (!tableRows) return
    const parseRow = (row: string) =>
      row
        .trim()
        .replace(/^\|/, '')
        .replace(/\|$/, '')
        .split('|')
        .map((cell) => cell.trim())
    const rows = tableRows.map(parseRow)
    const isSeparator = (cells: string[]) =>
      cells.length > 0 && cells.every((c) => /^:?-+:?$/.test(c))
    let header: string[] | null = null
    let body = rows
    if (rows.length >= 2 && isSeparator(rows[1])) {
      header = rows[0]
      body = rows.slice(2)
    }
    nodes.push(
      <table key={`tbl-${nodes.length}`} className="my-2 w-full border-collapse text-[13px]">
        {header && (
          <thead>
            <tr>
              {header.map((cell, i) => (
                <th
                  key={i}
                  className="border border-line bg-raised px-2 py-1 text-left font-semibold"
                >
                  {renderInline(cell, `th-${nodes.length}-${i}`)}
                </th>
              ))}
            </tr>
          </thead>
        )}
        <tbody>
          {body.map((row, ri) => (
            <tr key={ri}>
              {row.map((cell, ci) => (
                <td key={ci} className="border border-line px-2 py-1 align-top">
                  {renderInline(cell, `td-${nodes.length}-${ri}-${ci}`)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>,
    )
    tableRows = null
  }

  for (const rawLine of text.split('\n')) {
    const line = rawLine.trimEnd()

    // Fenced code block: verbatim lines between ``` markers.
    if (fence) {
      if (/^\s*```\s*$/.test(line)) flushFence()
      else fence.push(rawLine)
      continue
    }
    if (/^\s*```/.test(line)) {
      flushParagraph()
      flushList()
      flushTable()
      fence = []
      continue
    }

    // Pipe table rows accumulate until a non-table line arrives.
    const trimmed = line.trim()
    if (trimmed.startsWith('|') && trimmed.endsWith('|') && trimmed.length > 1) {
      flushParagraph()
      flushList()
      flushFence()
      if (!tableRows) tableRows = []
      tableRows.push(trimmed)
      continue
    }
    flushTable()

    const heading = /^(#{1,4})\s+(.*)/.exec(line)
    const bullet = /^\s*[-*]\s+(.*)/.exec(line)
    const numbered = /^\d+[.)]\s+(.*)/.exec(line)
    if (heading) {
      flushParagraph()
      flushList()
      const level = heading[1].length
      nodes.push(
        <p
          key={`h-${nodes.length}`}
          className={
            level <= 2
              ? 'mt-3 mb-1 font-serif text-lg font-semibold'
              : 'mt-2 mb-1 font-semibold'
          }
        >
          {renderInline(heading[2], `h-${nodes.length}`)}
        </p>,
      )
    } else if (bullet) {
      flushParagraph()
      if (!list || list.ordered) {
        flushList()
        list = { ordered: false, items: [] }
      }
      list.items.push(bullet[1])
    } else if (numbered) {
      flushParagraph()
      if (!list || !list.ordered) {
        flushList()
        list = { ordered: true, items: [] }
      }
      list.items.push(numbered[1])
    } else if (trimmed === '') {
      flushParagraph()
      flushList()
    } else {
      flushList()
      paragraph.push(trimmed)
    }
  }
  flushParagraph()
  flushList()
  flushFence()
  flushTable()

  return <div className="text-[15px]">{nodes}</div>
}

// ---------------------------------------------------------------------------
// Emergency banner (high-visibility, non-diagnostic, hotline badges)
// ---------------------------------------------------------------------------

export function EmergencyBanner({ payload }: { payload: EmergencyPayload }) {
  const [copiedNumber, setCopiedNumber] = useState<string | null>(null)
  return (
    <div
      role="alert"
      className="rounded-2xl border p-4"
      style={{
        backgroundColor: 'var(--kd-bad-bg)',
        borderColor: 'var(--kd-bad-border)',
      }}
    >
      <p className="flex items-center gap-2 font-serif text-lg font-bold" style={{ color: 'var(--kd-bad)' }}>
        <AlertTriangle size={18} /> {payload.headline}
      </p>
      <p className="mt-1.5 text-sm leading-relaxed" style={{ color: 'var(--kd-ink)' }}>
        {payload.message} KinDesk cannot assess medical emergencies — if you are worried
        about someone right now, contact emergency services immediately.
      </p>
      <div className="mt-3 grid grid-cols-1 gap-2 sm:grid-cols-2">
        {payload.hotlines.map((h) => (
          <div
            key={h.region}
            className="rounded-xl border bg-card/70 p-2.5"
            style={{ borderColor: 'var(--kd-line)' }}
          >
            <p className="text-[11px] font-medium uppercase tracking-wide text-ink3">
              {h.region} · {h.label}
            </p>
            <div className="mt-1 flex flex-wrap items-center gap-2">
              {h.numbers.map((num) => (
                <span key={num} className="inline-flex items-center gap-1">
                  <a
                    href={`tel:${num}`}
                    className="inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 font-mono text-sm font-bold hover:underline"
                    style={{
                      color: 'var(--kd-bad)',
                      borderColor: 'var(--kd-bad-border)',
                    }}
                    title={`Call ${num}`}
                  >
                    <PhoneCall size={12} /> {num}
                  </a>
                  <button
                    className="rounded-full p-1 text-ink3 hover:text-ink"
                    title={`Copy ${num}`}
                    onClick={async () => {
                      if (await copyText(num)) {
                        setCopiedNumber(num)
                        window.setTimeout(() => setCopiedNumber(null), 1500)
                      }
                    }}
                  >
                    {copiedNumber === num ? (
                      <Check size={12} className="text-sage" />
                    ) : (
                      <Copy size={12} />
                    )}
                  </button>
                </span>
              ))}
            </div>
          </div>
        ))}
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Tool trace drawer
// ---------------------------------------------------------------------------

function ToolTracesDrawer({ traces }: { traces: ToolTrace[] }) {
  return (
    <details className="group mt-2 rounded-xl border border-line bg-card/60">
      <summary className="cursor-pointer select-none px-3.5 py-2 text-xs font-medium text-ink2 hover:text-ink">
        Local Math &amp; Sources · {traces.length} verified check{traces.length === 1 ? '' : 's'}
        <span className="ml-2 font-normal text-ink3">100% local · deterministic</span>
      </summary>
      <ul className="space-y-2 border-t border-line px-3.5 py-3">
        {traces.map((t, i) => (
          <li key={`${t.call_id ?? t.tool}-${i}`} className="rounded-lg bg-raised/60 p-2.5">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-mono text-xs font-semibold text-sage">{t.tool}</span>
              {typeof t.duration_ms === 'number' && (
                <span className="kd-badge kd-badge-neutral font-mono text-[10px]">
                  {t.duration_ms} ms
                </span>
              )}
            </div>
            {t.summary && <p className="mt-1 text-xs leading-relaxed text-ink2">{t.summary}</p>}
            {t.arguments && Object.keys(t.arguments).length > 0 && (
              <p className="mt-1 break-all font-mono text-[10px] text-ink3">
                args: {JSON.stringify(t.arguments)}
              </p>
            )}
            {t.equation_trace && (
              <pre className="mt-1.5 overflow-x-auto rounded-md bg-canvas p-2 font-mono text-[11px] text-ink2">
                {t.equation_trace}
              </pre>
            )}
          </li>
        ))}
      </ul>
    </details>
  )
}

// ---------------------------------------------------------------------------
// Main chat view
// ---------------------------------------------------------------------------

export function AskKinDeskView({ memberId, firstName, autoQuestion, onAutoQuestionHandled }: Props) {
  const [messages, setMessages] = useState<LiveChatMessage[]>([])
  const [loadingHistory, setLoadingHistory] = useState(true)
  const [input, setInput] = useState('')
  const [streaming, setStreaming] = useState(false)
  const [historyError, setHistoryError] = useState<string | null>(null)
  const abortRef = useRef<AbortController | null>(null)
  const threadRef = useRef<HTMLDivElement>(null)
  const lastAutoRef = useRef<string | null>(null)
  const tmpIdRef = useRef(-1)

  // Load this member's persisted chat history (strictly scoped server-side).
  useEffect(() => {
    let cancelled = false
    setLoadingHistory(true)
    setHistoryError(null)
    getChatHistory(memberId)
      .then((history) => {
        if (cancelled) return
        const loaded = history.map((m) => ({
          ...m,
          tool_traces: m.tool_traces ?? [],
          streaming: false,
        }))
        // Merge ahead of any in-flight local (id < 0) messages instead of
        // overwriting them.
        setMessages((prev) => [...loaded, ...prev.filter((m) => m.id < 0)])
      })
      .catch((err) => {
        if (!cancelled) setHistoryError(err instanceof Error ? err.message : 'Failed to load chat history.')
      })
      .finally(() => {
        if (!cancelled) setLoadingHistory(false)
      })
    return () => {
      cancelled = true
      abortRef.current?.abort()
    }
  }, [memberId])

  // Auto-scroll during streaming.
  useEffect(() => {
    const el = threadRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [messages])

  function updateTmp(id: number, patch: (msg: LiveChatMessage) => LiveChatMessage) {
    setMessages((prev) => prev.map((m) => (m.id === id ? patch(m) : m)))
  }

  async function send(text: string) {
    const trimmed = text.trim()
    if (!trimmed || streaming) return
    setInput('')

    const userId = tmpIdRef.current--
    const tmpId = tmpIdRef.current--
    const userRow: LiveChatMessage = {
      id: userId,
      member_id: memberId,
      role: 'user',
      content: trimmed,
      thinking: null,
      tool_traces: [],
      llm_tier: null,
      created_at: new Date().toISOString(),
    }
    const assistantRow: LiveChatMessage = {
      id: tmpId,
      member_id: memberId,
      role: 'assistant',
      content: '',
      thinking: null,
      tool_traces: [],
      llm_tier: null,
      created_at: new Date().toISOString(),
      streaming: true,
    }
    setMessages((prev) => [...prev, userRow, assistantRow])
    setStreaming(true)

    const controller = new AbortController()
    abortRef.current = controller
    const pendingCalls = new Map<string, { name: string; args: Record<string, unknown> }>()

    const handleEvent = (ev: SSEEvent) => {
      const data = (ev.data ?? {}) as Record<string, unknown>
      switch (ev.event) {
        case 'token':
          updateTmp(tmpId, (m) => ({ ...m, content: m.content + String(data.text ?? '') }))
          break
        case 'thinking':
          updateTmp(tmpId, (m) => ({ ...m, thinking: (m.thinking ?? '') + String(data.text ?? '') }))
          break
        case 'tier':
          updateTmp(tmpId, (m) => ({
            ...m,
            llm_tier: data.tier ? String(data.tier) : m.llm_tier,
            tier_model: data.model ? String(data.model) : m.tier_model,
          }))
          break
        case 'tool_call': {
          const callId = String(data.call_id ?? `call_${pendingCalls.size}`)
          const name = String(data.name ?? 'tool')
          const args = (data.arguments ?? {}) as Record<string, unknown>
          pendingCalls.set(callId, { name, args })
          updateTmp(tmpId, (m) => ({
            ...m,
            tool_traces: [
              ...m.tool_traces,
              { tool: name, arguments: args, call_id: callId, summary: null, duration_ms: null },
            ],
          }))
          break
        }
        case 'tool_result': {
          const callId = String(data.call_id ?? '')
          const result = (data.result ?? {}) as {
            summary?: string | null
            duration_ms?: number | null
            data?: { equation_trace?: string } | null
          }
          updateTmp(tmpId, (m) => ({
            ...m,
            tool_traces: m.tool_traces.map((t) =>
              (t.call_id ?? undefined) === callId
                ? {
                    ...t,
                    summary: result.summary ?? t.summary,
                    duration_ms: result.duration_ms ?? t.duration_ms,
                    equation_trace: result.data?.equation_trace ?? t.equation_trace,
                  }
                : t,
            ),
          }))
          break
        }
        case 'emergency':
          updateTmp(tmpId, (m) => ({
            ...m,
            emergency: data as unknown as EmergencyPayload,
            content: String(data.message ?? m.content),
          }))
          break
        case 'error':
          updateTmp(tmpId, (m) => ({ ...m, error: String(data.message ?? 'Unknown error') }))
          break
        case 'done': {
          const incoming = Array.isArray(data.tool_traces)
            ? (data.tool_traces as ToolTrace[])
            : null
          updateTmp(tmpId, (m) => ({
            ...m,
            streaming: false,
            // Preserve equation traces already attached locally when the done
            // payload omits them.
            tool_traces: incoming
              ? incoming.map((t) => {
                  const local = m.tool_traces.find(
                    (lt) =>
                      (t.call_id != null && lt.call_id === t.call_id) ||
                      (t.call_id == null && lt.tool === t.tool),
                  )
                  return t.equation_trace == null && local?.equation_trace != null
                    ? { ...t, equation_trace: local.equation_trace }
                    : t
                })
              : m.tool_traces,
            thinking: typeof data.thinking === 'string' && data.thinking ? data.thinking : m.thinking,
            llm_tier: data.tier ? String(data.tier) : m.llm_tier,
          }))
          break
        }
        default:
          break
      }
    }

    try {
      await streamPostSSE(chatUrl(memberId), { message: trimmed }, handleEvent, controller.signal)
      updateTmp(tmpId, (m) => ({ ...m, streaming: false }))
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') {
        updateTmp(tmpId, (m) => ({ ...m, streaming: false, stopped: true }))
      } else {
        const message = err instanceof ApiError ? err.message : 'Connection to the local model failed.'
        updateTmp(tmpId, (m) => ({ ...m, streaming: false, error: message }))
      }
    } finally {
      // Only clear if this controller is still the active one — a stale stream
      // finishing after a newer send must not reset its state.
      if (abortRef.current === controller) {
        abortRef.current = null
        setStreaming(false)
      }
    }
  }

  // Handoff from Overview (quick-ask bar / doctor questions / summarize chip).
  // Wait for the current member's history to finish loading so the handoff
  // message is never clobbered by (or clobbers) the history response.
  useEffect(() => {
    if (loadingHistory) return
    if (autoQuestion && autoQuestion !== lastAutoRef.current) {
      lastAutoRef.current = autoQuestion
      void send(autoQuestion)
      onAutoQuestionHandled?.()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoQuestion, memberId, loadingHistory])

  function onSubmit(e: FormEvent) {
    e.preventDefault()
    void send(input)
  }

  async function onClearChat() {
    abortRef.current?.abort()
    try {
      await clearChatHistory(memberId)
    } catch {
      /* even if the server call fails, clear the local thread */
    }
    setMessages([])
  }

  return (
    <div className="mx-auto flex max-w-4xl flex-col px-4 pb-8 sm:px-6" style={{ minHeight: 'calc(100vh - 130px)' }}>
      {/* Header */}
      <div className="pt-2">
        <p className="text-[11px] font-medium uppercase tracking-[0.18em] text-ink3">
          Ask KinDesk · {firstName}&apos;s isolated vault
        </p>
        <div className="mt-1 flex items-center justify-between gap-3">
          <h1 className="font-serif text-2xl tracking-tight sm:text-3xl">Local Medical Companion</h1>
          <button
            className="kd-btn kd-btn-ghost px-3 py-1.5 text-xs"
            onClick={onClearChat}
            disabled={streaming || messages.length === 0}
          >
            <Trash2 size={13} /> Clear chat
          </button>
        </div>
      </div>

      {/* Thread */}
      <div
        ref={threadRef}
        className="mt-4 flex-1 space-y-5 overflow-y-auto rounded-2xl border border-line bg-backdrop/40 p-4"
        style={{ maxHeight: 'calc(100vh - 330px)', minHeight: '280px' }}
      >
        {loadingHistory && (
          <p className="text-center text-sm text-ink3">Loading chat history from the local vault…</p>
        )}
        {historyError && (
          <p role="alert" className="kd-badge kd-badge-bad mx-auto w-fit">
            {historyError}
          </p>
        )}
        {!loadingHistory && messages.length === 0 && (
          <div className="flex h-full flex-col items-center justify-center gap-4 py-10 text-center">
            <p className="max-w-md font-serif text-xl text-ink2">
              Ask anything about {firstName}&apos;s saved records — answers are computed
              locally and strictly scoped to this family member.
            </p>
            <div className="flex flex-wrap justify-center gap-2">
              {SUGGESTIONS.map((s) => (
                <button
                  key={s}
                  className="kd-btn kd-btn-outline px-3.5 py-1.5 text-xs"
                  onClick={() => void send(s)}
                >
                  {s}
                </button>
              ))}
            </div>
          </div>
        )}

        {messages.map((msg) =>
          msg.role === 'user' ? (
            <div key={msg.id} className="flex justify-end">
              <div className="max-w-[85%] rounded-2xl rounded-br-sm border border-line bg-raised px-4 py-2.5 text-[15px] leading-relaxed sm:max-w-[75%]">
                {msg.content}
              </div>
            </div>
          ) : (
            <div key={msg.id} className="flex flex-col items-start gap-1">
              {msg.emergency && <EmergencyBanner payload={msg.emergency} />}
              {!msg.emergency && msg.content && (
                <div className="max-w-[92%] text-ink">
                  <Markdown text={msg.content} />
                </div>
              )}
              {msg.streaming && !msg.content && !msg.emergency && (
                <p className="flex items-center gap-2 text-sm text-ink3">
                  <span className="h-2 w-2 animate-pulse rounded-full bg-sage" aria-hidden="true" />
                  MedGemma 2 is thinking locally…
                </p>
              )}
              {msg.error && (
                <p role="alert" className="kd-badge kd-badge-bad">
                  {msg.error}
                </p>
              )}
              {msg.stopped && <p className="text-xs text-ink3">Generation stopped.</p>}

              {(msg.tool_traces.length > 0 || (msg.thinking && msg.thinking.trim())) && (
                <div className="w-full max-w-[92%]">
                  {msg.tool_traces.length > 0 && <ToolTracesDrawer traces={msg.tool_traces} />}
                  {msg.thinking && msg.thinking.trim() && (
                    <details className="group mt-2 rounded-xl border border-line bg-card/60">
                      <summary className="cursor-pointer select-none px-3.5 py-2 text-xs font-medium text-ink2 hover:text-ink">
                        Model reasoning trace
                        {msg.streaming && (
                          <span className="ml-2 inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-sage align-middle" />
                        )}
                      </summary>
                      <pre className="overflow-x-auto whitespace-pre-wrap border-t border-line px-3.5 py-2.5 font-mono text-[11px] leading-relaxed text-ink3">
                        {msg.thinking}
                      </pre>
                    </details>
                  )}
                </div>
              )}

              {!msg.streaming && (msg.content || msg.emergency) && (
                <div className="mt-1 flex items-center gap-2">
                  <button
                    className="kd-btn kd-btn-ghost px-2 py-1 text-[11px]"
                    onClick={() => void copyText(msg.content)}
                  >
                    <Copy size={12} /> Copy
                  </button>
                  {msg.llm_tier && (
                    <span className="kd-badge kd-badge-neutral text-[10px]">
                      {TIER_LABEL[msg.llm_tier] ?? msg.llm_tier}
                    </span>
                  )}
                </div>
              )}
            </div>
          ),
        )}
      </div>

      {/* Composer */}
      <form onSubmit={onSubmit} className="mt-3 flex gap-2">
        <input
          className="kd-input flex-1 rounded-full px-5 py-3 text-[15px]"
          placeholder={`Message KinDesk about ${firstName}'s records…`}
          value={input}
          onChange={(e) => setInput(e.target.value)}
          disabled={streaming}
          aria-label="Chat message"
        />
        {streaming ? (
          <button
            type="button"
            className="kd-btn kd-btn-danger px-5 py-3"
            onClick={() => abortRef.current?.abort()}
          >
            <Square size={15} /> Stop
          </button>
        ) : (
          <button type="submit" className="kd-btn kd-btn-primary px-5 py-3" disabled={!input.trim()}>
            Send
          </button>
        )}
      </form>

      {/* Mandatory HAI-DEF non-diagnostic footer */}
      <p className="mt-3 border-t border-line pt-3 text-center text-[11px] leading-relaxed text-ink3">
        Answers stay in your local vault and are strictly scoped to {firstName}. For acute
        emergencies (chest pain, stroke signs, breathing trouble), call 112 / 108 / 911
        immediately.
      </p>
    </div>
  )
}
