import { memo, useEffect, useRef, useState } from 'react'
import MathText from './MathText'
import { errorMessage } from './errors'
import './LegacyCouncil.css'

const API_BASE = import.meta.env.VITE_API_BASE || ''
const VERDICT = { correct: '정확', minor_gap: '사소한 공백', incomplete: '불완전', wrong: '오류' }

// Reads the NDJSON progress stream; resolves with the final result line.
async function streamCouncil(body, onProgress) {
  const res = await fetch(`${API_BASE}/api/council/stream`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!res.ok) {
    throw new Error(errorMessage(await res.json().catch(() => ({}))))
  }
  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  for (;;) {
    const { value, done } = await reader.read()
    buffer += decoder.decode(value, { stream: !done })
    let nl
    while ((nl = buffer.indexOf('\n')) >= 0) {
      const line = buffer.slice(0, nl).trim()
      buffer = buffer.slice(nl + 1)
      if (!line) continue
      const event = JSON.parse(line)
      if (event.type === 'progress') onProgress(event)
      else if (event.type === 'error') throw new Error(event.message)
      else if (event.type === 'result') return event
    }
    if (done) throw new Error('서버 연결이 끊겼습니다. 다시 시도하세요.')
  }
}

// Collapsed drafts are proof-length LaTeX; typeset them only once opened.
function PanelSolution({ s }) {
  const [opened, setOpened] = useState(false)
  return (
    <details className="panel-sub" onToggle={(e) => e.currentTarget.open && setOpened(true)}>
      <summary>풀이 {s.label} · {s.model_name}</summary>
      {opened && (
        <>
          <MathText>{s.solution}</MathText>
          {s.verdicts.filter((v) => v.first_error || v.comment).map((v, i) => (
            <div key={i} className="referee-note">
              <b>심사 {v.by} · {VERDICT[v.verdict] || v.verdict}</b>
              <MathText>{[v.first_error && `첫 오류: ${v.first_error}`, v.comment].filter(Boolean).join('\n\n')}</MathText>
            </div>
          ))}
        </>
      )}
    </details>
  )
}

// Memoized: `detail` keeps its identity, so past turns skip re-rendering on keystrokes.
const PanelDetail = memo(function PanelDetail({ detail }) {
  if (!detail) return null
  return (
    <details className="panel-detail">
      <summary>
        패널 풀이와 교차 검증 보기 ·{' '}
        {detail.final.verified_by_panel ? '검증 통과 풀이 있음' : '검증 통과 풀이 없음'}
      </summary>
      <table className="verdict-table">
        <thead>
          <tr><th>풀이</th><th>모델</th><th>최종 답</th><th>심사 결과</th></tr>
        </thead>
        <tbody>
          {detail.summary.map((s) => (
            <tr key={s.label} className={s.passed ? 'passed' : ''}>
              <td>{s.label}{s.revisions ? ` (수정 ${s.revisions}회)` : ''}</td>
              <td>{s.model_name}</td>
              <td>{s.error ? '호출 실패' :<MathText>{s.answer ? `$${s.answer}$` : '—'}</MathText>}</td>
              <td>{s.verdicts.map((v) => `${v.by}: ${VERDICT[v.verdict] || v.verdict}`).join(' · ') || '심사 없음'}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {detail.summary.map((s) => <PanelSolution key={s.label} s={s} />)}
    </details>
  )
})

function formatSeconds(total) {
  const secs = Math.max(0, Math.ceil(total))
  if (secs < 60) return `${secs}초`
  const mins = Math.floor(secs / 60)
  return secs % 60 ? `${mins}분 ${secs % 60}초` : `${mins}분`
}

function limitInfo(l, now) {
  if (!l) return null
  if (l.exhausted) {
    const left = l.retry_after_seconds
      ? l.as_of * 1000 + l.retry_after_seconds * 1000 - now
      : null
    if (left === null) return { level: 'over', text: '한도 소진 · 잠시 후 다시 시도하세요' }
    if (left > 0)
      return { level: 'over', text: `한도 소진 · ${formatSeconds(left / 1000)} 후 재시도 가능` }
    return { level: 'over', text: '한도 소진 · 지금 다시 시도할 수 있습니다' }
  }
  const parts = []
  if (l.remaining_tokens != null && l.limit_tokens != null)
    parts.push(`분당 토큰 ${l.remaining_tokens.toLocaleString()}/${l.limit_tokens.toLocaleString()}`)
  if (l.remaining_requests != null && l.limit_requests != null)
    parts.push(`요청 ${l.remaining_requests.toLocaleString()}/${l.limit_requests.toLocaleString()}`)
  if (l.used_tokens != null) parts.push(`직전 호출 ${l.used_tokens.toLocaleString()}토큰`)
  if (!parts.length) return null
  const ratio =
    l.remaining_tokens != null && l.limit_tokens ? l.remaining_tokens / l.limit_tokens : 1
  return { level: ratio <= 0.2 ? 'low' : 'ok', text: parts.join(' · ') }
}


// Owns the 1-second clock so only the rate-limit chips re-render each tick.
function StatusRow({ models, limits }) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(id)
  }, [])
  return (
    <div className="status-row">
      {models.map((m) => {
        const info = limitInfo(limits[m.id], now)
        return (
          <div key={m.id} className="status-chip">
            <span className={`badge ${m.mock ? 'mock' : 'live'}`}>
              {m.name} {m.mock ? '(mock)' : '(live)'}
            </span>
            {info && <span className={`limit ${info.level}`}>{info.text}</span>}
          </div>
        )
      })}
    </div>
  )
}

function App() {
  const [question, setQuestion] = useState('')
  const [chairman, setChairman] = useState('claude')
  const [status, setStatus] = useState(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(null)
  const [limits, setLimits] = useState({})
  const [conversations, setConversations] = useState([])
  // null = a new chat that hasn't been saved yet (no question answered).
  const [conversationId, setConversationId] = useState(null)
  // Each turn: { question, answer, chairmanName }. answer is null while pending.
  const [turns, setTurns] = useState([])
  const bottomRef = useRef(null)
  // Bumped whenever the user switches chats, so a response that arrives after
  // they've moved on doesn't get drawn into the wrong chat.
  const viewRef = useRef(0)

  useEffect(() => {
    fetch(`${API_BASE}/api/status`)
      .then((r) => r.json())
      .then((s) => {
        setStatus(s)
        setChairman(s.default_chairman)
        setLimits(s.limits || {})
      })
      .catch(() => setError('백엔드에 연결할 수 없습니다. FastAPI 서버가 실행 중인가요?'))
    refreshConversations()
  }, [])

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [turns, loading, error])

  function refreshConversations() {
    fetch(`${API_BASE}/api/conversations`)
      .then((r) => r.json())
      .then(setConversations)
      .catch(() => {})
  }

  function newChat() {
    viewRef.current += 1
    setConversationId(null)
    setTurns([])
    setError(null)
    setLoading(false)
  }

  async function openChat(id) {
    if (id === conversationId) return
    viewRef.current += 1
    const view = viewRef.current
    setError(null)
    setLoading(false)
    try {
      const res = await fetch(`${API_BASE}/api/conversations/${id}`)
      if (!res.ok) throw new Error('대화를 불러오지 못했습니다.')
      const conv = await res.json()
      if (view !== viewRef.current) return
      setConversationId(conv.id)
      setTurns(
        conv.turns.map((t) => ({
          question: t.question,
          answer: t.answer,
          chairmanName: t.chairman_name,
        })),
      )
    } catch (err) {
      setError(err.message)
      refreshConversations()
    }
  }

  async function deleteChat(e, id) {
    e.stopPropagation()
    if (!confirm('이 대화를 삭제할까요?')) return
    await fetch(`${API_BASE}/api/conversations/${id}`, { method: 'DELETE' })
    if (id === conversationId) newChat()
    refreshConversations()
  }

  async function ask(e) {
    e?.preventDefault()
    const q = question.trim()
    if (!q || loading) return
    const view = viewRef.current
    setLoading(true)
    setError(null)
    setQuestion('')
    setTurns((prev) => [...prev, { question: q, answer: null }])
    try {
      const data = await streamCouncil(
        { question: q, chairman, conversation_id: conversationId },
        (event) => {
          if (view !== viewRef.current) return
          setTurns((prev) => [...prev.slice(0, -1), { ...prev.at(-1), progress: event.message }])
        },
      )
      setLimits(data.limits)
      refreshConversations()
      if (view !== viewRef.current) return
      setConversationId(data.conversation_id)
      setTurns((prev) => [
        ...prev.slice(0, -1),
        { question: q, answer: data.final.answer, chairmanName: data.final.chairman_name, detail: data },
      ])
    } catch (err) {
      if (view !== viewRef.current) return
      // Drop the pending turn and give the question back so it can be retried.
      setTurns((prev) => prev.slice(0, -1))
      setQuestion(q)
      setError(err.message || '요청 중 오류가 발생했습니다.')
    } finally {
      if (view === viewRef.current) setLoading(false)
    }
  }

  function onKeyDown(e) {
    if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault()
      ask()
    }
  }

  return (
    <div className="layout">
      <aside className="sidebar">
        <button className="new-chat" onClick={newChat}>
          + 새 채팅
        </button>
        <nav className="chat-list">
          {conversations.length === 0 && <p className="chat-empty">아직 대화가 없습니다.</p>}
          {conversations.map((c) => (
            <div
              key={c.id}
              className={`chat-item ${c.id === conversationId ? 'active' : ''}`}
              onClick={() => openChat(c.id)}
              title={c.title}
            >
              <span className="chat-title">{c.title}</span>
              <button
                className="chat-delete"
                onClick={(e) => deleteChat(e, c.id)}
                aria-label="대화 삭제"
              >
                ×
              </button>
            </div>
          ))}
        </nav>
      </aside>

      <div className="page">
        <header className="page-header">
          <h1>Council · 자연어 풀이</h1>
          <p>독립 풀이 → 익명 교차 검증 → 반박된 풀이 수정 → 의장이 검증을 통과한 풀이를 선택합니다. 모델의 검증이며, 기계 검증은 수학 연구실(Lean)을 사용하세요.</p>
          {status && <StatusRow models={status.models} limits={limits} />}
        </header>

        <main className="thread">
          {turns.map((t, i) => (
            <div className="turn" key={i}>
              <div className="bubble user">{t.question}</div>
              {t.answer ? (
                <div className="bubble answer">
                  <div className="answer-meta">{t.chairmanName} 의장 · 최종 답변</div>
                  <MathText>{t.answer}</MathText>
                  <PanelDetail detail={t.detail} />
                </div>
              ) : (
                <div className="bubble answer pending" role="status">
                  <span className="spinner" aria-hidden="true" />
                  {t.progress || '풀이를 시작하는 중…'}
                  <small className="pending-note">고난도 문제는 수십 분 걸릴 수 있습니다. 창을 닫으면 작업이 중단됩니다.</small>
                </div>
              )}
            </div>
          ))}
          {error && <p className="error">{error}</p>}
          <div ref={bottomRef} />
        </main>

        <form className="ask-form" onSubmit={ask}>
          <textarea
            placeholder={turns.length ? '이어서 질문하세요...' : '문제를 입력하세요. LaTeX($x^2$) 사용 가능'}
            value={question}
            onChange={(e) => setQuestion(e.target.value)}
            onKeyDown={onKeyDown}
            rows={2}
          />
          <div className="ask-controls">
            <label>
              의장 모델
              <select value={chairman} onChange={(e) => setChairman(e.target.value)}>
                {status?.models.map((m) => (
                  <option key={m.id} value={m.id}>{m.name}</option>
                ))}
              </select>
            </label>
            <button type="submit" disabled={loading || !question.trim()}>
              {loading ? '풀이 중...' : '풀기'}
            </button>
          </div>
        </form>
      </div>
    </div>
  )
}

export default App
