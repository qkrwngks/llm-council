import { useCallback, useEffect, useRef, useState } from 'react'
import LegacyCouncil from './LegacyCouncil'
import MathText from './MathText'
import { errorMessage } from './errors'
import './App.css'

const BASE = import.meta.env.VITE_API_BASE || ''
const ROOT = '/api/research'
const labels = {
  draft: '연구 준비', awaiting_review: '명제 확인 필요', ready: '탐색 준비', running: '연구 중',
  verified: '형식 검증됨', blocked: '검토·재시도 필요', interrupted: '중단됨',
  unverified: '미검증', checking: '검증 중', failed: '검증 실패', rejected: '허용 조건 위반',
  unavailable: '검증기 연결 필요', timeout: '시간 제한', completed: '완료',
  cited: '인용된 가정', conditionally_verified: '조건부 검증됨',
  open: '열림', closed: '닫힘', split: '분해됨', sketching: '스케치 중', filling: '빈칸 채우는 중',
  assembled: '조립됨', complete: '완성', invalid: '스케치 오류', stopped: '멈춤',
  budget: '비용 한도 도달', unproved: '증명 못 함', untried: '대기', proved: '증명됨', refuted: '반례 후보', disputed: '반론 있음',
  promising: '유망', doubtful: '의심', trivial: '자명', false: '틀림 지적',
  checked: '인용 대조·교차 검토 통과', issues: '검토 지적 있음', unaudited: '교차 검토 없음', incomplete: '일부 설명 없음',
}
const ideaKinds = { conjecture: '추측', technique: '기법', obstacle: '장애물' }
// Cheaper models for routine work (reading papers, filling holes); '' means the writer's own model.
const cheapModels = effort => [
  ['claude-opus-5-5', `Claude Opus 5.5 · ${effort} 추론 (기본)`],
  ['claude-sonnet-5-5', `Claude Sonnet 5.5 · ${effort} 추론 (가장 저렴)`],
  ['', '증명·전략 모델과 같음 (가장 비쌈)'],
]
// Hole filling defaults to Gemini: Claude's seats already plan and write, and a failed
// hole still passes to the other families in turn.
const fillers = [['gemini-4-argon', 'Gemini 4 Argon · 높은 추론 (기본)'], ...cheapModels('보통').map(([id, label]) => [id, label.replace(' (기본)', '')])]
const readers = cheapModels('낮은')
const holeBy = by => !by ? '' : by.startsWith('automation:') ? `자동화 · ${by.slice(11)}` : by.startsWith('model:') ? `채우기 모델 · ${by.slice(6)}` : by.startsWith('split:') ? `분해 · ${by.slice(6)}` : by

const tag = t => t.toUpperCase()
// A run in progress is the truth; the project status can lag behind it.
const isRunning = p => p?.status === 'running' || p?.runs?.at(-1)?.status === 'running'
// Mirrors proof_orchestrator.settled: usable as a dependency.
const settled = n => !!n?.confirmed && (n.status === 'verified' || n.kind === 'cited')
const satisfied = (project, id) => settled(project.nodes.find(x => x.id === id))
// The routes a node can take: one list for a lemma, one per plan for a goal reached by several plans.
const routes = n => n.alternatives?.length ? n.alternatives : [n]

function Plans({ project }) {
  const byId = Object.fromEntries(project.nodes.map(n => [n.id, n]))
  return <><h2>계획 {project.plans.length}개 · 같은 목표로 가는 서로 다른 경로</h2>
    <p className="w-hint">목표 정리는 어느 한 계획의 보조정리가 모두 검증되면 증명을 시도합니다. 여러 계획에 똑같이 나오는 보조정리는 한 번만 증명합니다. 교차 비판을 켜면 각 계획을 다른 모델이 비판하고, 작성한 모델이 그 비판과 다른 계획을 보고 고칩니다. 비판 점수는 진행률이 같을 때 탐색 순서를 정합니다.</p>
    {project.plans.map(plan => { const ids = plan.lemma_ids.filter(id => byId[id]); const done = ids.filter(id => settled(byId[id])).length; return <article className="w-plan" key={plan.tag}>
      <div className="w-inline"><b>계획 {tag(plan.tag)}</b><span className="w-hint">보조정리 {ids.length}개 중 {done}개 완료{plan.model && ` · ${plan.model}`}{plan.lens && ` · 관점: ${plan.lens}`}</span>{plan.revised && <span className="w-badge w-closed">비판 반영해 수정됨</span>}</div>
      {plan.strategies.map((s, i) => <MathText className="w-prose-md" key={i}>{s}</MathText>)}
      {plan.critique && <div className="w-critique"><div className="w-inline"><b>교차 비판</b><span className="w-hint">{plan.critique.by} · 완성 가능성 {plan.critique.score}/10</span></div>
        {[['fatal_flaw', '치명적 문제'], ['missing_idea', '빠진 아이디어'], ['advice', '조언']].map(([key, label]) => plan.critique[key] && <MathText className="w-prose-md" key={key}>{`${label}: ${plan.critique[key]}`}</MathText>)}
        {plan.critique.suspect_lemmas?.length > 0 && <p className="w-hint">의심되는 보조정리(수정 전 id): {plan.critique.suspect_lemmas.join(', ')}</p>}
      </div>}
      <ul>{ids.map(id => <li key={id}><Badge status={byId[id].status} /> {byId[id].title} <small className="w-muted">{id}</small></li>)}</ul>
    </article> })}</>
}

function Sketches({ sketches }) {
  return <div className="w-sketches"><h3>스케치 ({sketches.length})</h3>
    {[...sketches].reverse().map(sk => { const closed = sk.holes.filter(h => h.status === 'closed').length; return <details key={sk.id} open={sk.status === 'filling' || sk.status === 'complete'}>
      <summary><Badge status={sk.status} /> <span>{sk.model} · 빈칸 {sk.holes.length}개 중 {closed}개 닫힘{sk.strategy ? ` · ${sk.strategy.slice(0, 40)}…` : ''}</span></summary>
      {sk.informal && <MathText className="w-prose-md">{sk.informal}</MathText>}
      <pre className="w-code-block">{sk.current || sk.sketch}</pre>
      <ol className="w-holes">{sk.holes.map(h => <li key={h.id} style={{ marginLeft: `${h.depth * 18}px` }}>
        <div className="w-inline"><Badge status={h.status} /><span className="w-hint">{holeBy(h.by)}{h.tries ? ` · 모델 시도 ${h.tries}회` : ''}</span></div>
        <pre className="w-diagnostic">{h.goal}</pre>
        {h.fill && <pre className="w-code-block">{h.fill}</pre>}
      </li>)}</ol>
    </details> })}
  </div>
}
// A seat can run when it has a key and is not out of credit or quota.
const usable = m => !m.mock && !m.blocked
const seatLabel = m => `${m.name}${m.model ? ` · ${m.model}` : ''}${m.mock ? ' · 키 없음' : m.blocked ? ' · 크레딧·한도 없음' : ''}`
const findingKinds = { result: '증명된 결과', technique: '기법', barrier: '막힌 지점', open_question: '열린 질문' }
const sample = {
  title: '자연수의 제곱 전개',
  problem: '모든 자연수 n에 대하여 (n + 1)² = n² + 2n + 1임을 증명하라.',
  assumptions: 'n은 0을 포함하는 자연수이다.',
  formal_statement: '∀ n : ℕ, (n + 1)^2 = n^2 + 2*n + 1',
}
const date = (seconds) => new Date(seconds * 1000).toLocaleString('ko-KR')

async function api(path, options) {
  const response = await fetch(BASE + path, {
    ...options,
    headers: { 'Content-Type': 'application/json', ...options?.headers },
  })
  const data = await response.json()
  if (!response.ok) throw new Error(errorMessage(data))
  return data
}
const post = (path, body = {}) => api(path, { method: 'POST', body: JSON.stringify(body) })

function Badge({ status }) {
  return <span className={`w-badge w-${status}`}>{labels[status] || status}</span>
}

function Citation({ citation }) {
  return <div className="w-citation">{citation.map(c => <div key={c.finding}>
    <p><b>{c.finding}</b> · <a href={c.paper.url} target="_blank" rel="noreferrer">{c.paper.title} ({c.paper.year}) ↗</a>{c.location && ` · ${c.location}`}</p>
    <MathText className="w-prose-md">{c.statement}</MathText>
    {c.conditions && <p className="w-hint">조건: {c.conditions}</p>}
    <blockquote>{c.quote}</blockquote>
  </div>)}</div>
}

function FrontierList({ title, items }) {
  if (!items.length) return null
  return <><h4>{title}</h4><ul>{items.map((item, i) => <li key={i}><MathText className="w-prose-md">{item.statement}</MathText> <small className="w-muted">{item.finding_ids.join(', ')}</small></li>)}</ul></>
}

function Survey({ project, busy, canRun, onRun }) {
  const [papers, setPapers] = useState(10)
  const [reader, setReader] = useState(readers[0][0])
  const lit = project.literature
  return <>
    <h2>선행 연구 조사</h2>
    <p className="w-hint">arXiv·Semantic Scholar에서 실제 논문을 찾아 증명된 결과·기법·막힌 지점·열린 질문을 정리합니다. 검색된 후보(최대 60편)는 모두 초록을 훑고, 그중 중요한 논문은 본문 전체를 정독합니다. 각 발견의 인용문이 실제 본문·초록에 있는지 기계로 대조하며, 통과한 발견만 연구 최전선과 전략 설계에 쓰입니다. 검색·선정·읽기는 저렴한 읽기 모델이 하고, 위에서 고른 증명·전략 모델은 마지막 연구 최전선 정리에만 씁니다. 읽은 논문은 한 편씩 바로 저장됩니다.</p>
    <div className="w-inline"><label className="w-hint">본문 정독 <select value={papers} onChange={e => setPapers(Number(e.target.value))} disabled={busy}>{[5, 10, 20, 30].map(n => <option key={n} value={n}>{n}편</option>)}</select></label><label className="w-hint">읽기 모델 <select value={reader} onChange={e => setReader(e.target.value)} disabled={busy}>{readers.map(([v, t]) => <option key={v} value={v}>{t}</option>)}</select></label><button className="w-primary" disabled={busy || !canRun} onClick={() => onRun(papers, reader)}>{lit ? '다시 조사하기' : '선행 연구 조사 →'}</button></div>
    {lit && <>
      <p className="w-hint">{date(lit.created_at)} · 읽기 {lit.reader || lit.model} · 최전선 정리 {lit.model} · 검색어: {lit.queries.join(' · ')} · 후보 {lit.candidates}편 · 정독 {lit.papers.length}편 · 초록 훑기 {lit.skimmed?.length || 0}편{lit.search_errors.length > 0 && ` · 일부 검색 실패: ${lit.search_errors.join('; ')}`}</p>
      {lit.status === 'reading' && <p className="w-notice">{busy ? '조사 중입니다. 읽은 논문부터 아래에 저장됩니다.' : '조사가 끝나기 전에 멈췄습니다. 아래는 그때까지 읽은 내용이며 연구 최전선은 정리되지 않았습니다.'}</p>}
      {lit.frontier ? <section className="w-frontier"><h3>연구 최전선</h3><MathText className="w-prose-md">{lit.frontier.starting_point}</MathText>
        <FrontierList title="알려진 결과" items={lit.frontier.known_results} /><FrontierList title="막힌 지점" items={lit.frontier.barriers} /><FrontierList title="열린 질문" items={lit.frontier.open_problems} />
        <p className="w-hint">전략·명제 제안은 이 최전선에서 출발하며, 필요한 기존 결과는 출처가 붙은 인용된 가정으로 제안됩니다.</p></section>
        : <p className="w-notice">원문 대조를 통과한 발견이 없어 연구 최전선을 정리하지 못했습니다.</p>}
      <h3>읽은 논문과 발견</h3>
      {lit.papers.map(paper => <article className="w-source" key={paper.key}>
        <a href={paper.url} target="_blank" rel="noreferrer">{paper.title} ↗</a>
        <p>{paper.authors.slice(0, 4).join(', ')} · {paper.year}{paper.citations != null && ` · 인용 ${paper.citations}회`} · {paper.text_scope === 'full_text' ? '본문을 읽음' : '초록만 읽음'}</p>
        {paper.comment && <p className="w-paper-comment">저자 메모: {paper.comment}</p>}
        {paper.why && <p>{paper.why}</p>}
        {paper.read_error && <p className="w-notice">읽기 실패: {paper.read_error}</p>}
        {lit.findings.filter(f => f.paper === paper.key).map(f => <div className={`w-finding${f.quote_verified ? '' : ' w-unchecked'}`} key={f.id}>
          <div className="w-inline"><b>{f.id}</b><span className="w-badge">{findingKinds[f.kind]}</span>{f.quote_verified ? <span className="w-badge w-verified">원문 대조 통과</span> : <span className="w-badge w-failed">원문에서 찾지 못함 · 사용 안 함</span>}</div>
          <MathText className="w-prose-md">{f.statement}</MathText>
          {f.conditions && <p className="w-hint">조건: {f.conditions}</p>}
          <blockquote>{f.quote}</blockquote>{f.location && <small className="w-muted">{f.location}</small>}
        </div>)}
      </article>)}
      {lit.skimmed?.length > 0 && <><h3>초록만 훑은 논문 ({lit.skimmed.length}편)</h3>
        {lit.skimmed.map(paper => { const found = lit.findings.filter(f => f.paper === paper.key); return <details className="w-source" key={paper.key}>
          <summary><a href={paper.url} target="_blank" rel="noreferrer">{paper.title} ↗</a> <span className="w-muted">· {paper.year} · 발견 {found.length}개</span></summary>
          {paper.comment && <p className="w-paper-comment">저자 메모: {paper.comment}</p>}
          {found.map(f => <div className={`w-finding${f.quote_verified ? '' : ' w-unchecked'}`} key={f.id}>
            <div className="w-inline"><b>{f.id}</b><span className="w-badge">{findingKinds[f.kind]}</span>{f.quote_verified ? <span className="w-badge w-verified">초록 대조 통과</span> : <span className="w-badge w-failed">초록에서 찾지 못함 · 사용 안 함</span>}</div>
            <MathText className="w-prose-md">{f.statement}</MathText><blockquote>{f.quote}</blockquote>
          </div>)}
        </details> })}</>}
    </>}
    <div className="w-divider" />
  </>
}

function Explore({ project, busy, canRun, onRun }) {
  const [count, setCount] = useState(4)
  const cases = project.nodes.filter(n => n.kind === 'case')
  const ideas = project.ideas || []
  const rounds = [...new Set(ideas.map(i => i.round))].sort((a, b) => b - a)
  const caseStatus = n => n.status === 'verified' ? 'proved' : n.refuted ? 'refuted' : n.searched ? 'unproved' : 'untried'
  return <>
    <h2>특수한 경우 사다리 · 아이디어 장부</h2>
    <p className="w-hint">어려운 문제를 정면으로 증명하기 전에 쉬운 경우부터 증명해 봅니다. 한 바퀴마다 ① 특수한 경우·작은 사례를 쉬운 것부터 제안하고 ② 수치 반례 검사 후 Lean으로 증명하며 ③ 증명된 경우와 막힌 경우에서 기법·장애물·추측을 읽어내고 ④ 다른 모델이 각 아이디어를 비판하고 ⑤ 추측은 수치로 검사한 뒤 다음 바퀴의 경우로 올립니다. 탐색 경우는 목표 정리의 의존관계나 검증 판정에 쓰이지 않습니다.</p>
    <div className="w-inline"><label className="w-hint">이번 바퀴 경우 수 <select value={count} onChange={e => setCount(Number(e.target.value))} disabled={busy}>{[2, 3, 4, 6, 8].map(n => <option key={n} value={n}>{n}개</option>)}</select></label><button className="w-primary" disabled={busy || !canRun} onClick={() => onRun(count)}>{project.explore_round ? `탐색 ${project.explore_round + 1}바퀴 →` : '탐색 시작 →'}</button><span className="w-hint">위의 모델·채우기 모델·시도 수·시간·비용 한도 설정을 씁니다.</span></div>
    {!ideas.length && !cases.length && <p className="w-muted">아직 탐색하지 않았습니다.</p>}
    {rounds.map(r => <section key={r} className="w-round"><h3>{r}바퀴 아이디어</h3>
      {ideas.filter(i => i.round === r).map(i => <article className="w-idea" key={i.id}>
        <div className="w-inline"><b>{i.id}</b><span className="w-badge">{ideaKinds[i.kind]}</span><Badge status={i.status} />{i.review && <span className="w-hint">검토 {i.review.by}: {labels[i.review.verdict]}</span>}{i.numeric_result && <span className="w-hint">수치 검사: {i.numeric_result.status === 'counterexample_candidate' ? '반례 후보' : '반례 못 찾음'}</span>}</div>
        <MathText className="w-prose-md">{i.text}</MathText>
        {i.review?.reason && <p className="w-hint">검토 의견: {i.review.reason}</p>}
        {i.statement && <pre className="w-code-block">{i.statement}</pre>}
        <p className="w-hint">{i.evidence?.length ? `근거: ${i.evidence.join(', ')}` : '근거 경우 없음'}{i.node_id && ` · 다음 바퀴 경우 ${i.node_id}`}</p>
      </article>)}</section>)}
    {cases.length > 0 && <><h3>탐색 경우 ({cases.filter(n => n.status === 'verified').length}/{cases.length} 증명)</h3><ul className="w-cases">{cases.map(n => <li key={n.id}><Badge status={caseStatus(n)} /> <b>{n.title}</b> <small className="w-muted">{n.id} · {n.round}바퀴{n.origin !== 'ladder' ? ` · ${n.origin}에서` : ''}</small>{n.why && <MathText className="w-prose-md">{n.why}</MathText>}<pre className="w-code-block">{n.statement}</pre></li>)}</ul></>}
  </>
}

// A natural-language reading of a Lean-verified proof (proof_explainer.py). Model output:
// shown next to the quoted Lean and the goals Lean itself reported, never as evidence.
function Explanation({ node, compact = false }) {
  const e = node.explanation
  if (!e) return null
  const goals = Object.fromEntries((e.lean_goals || []).map(g => [g.line, g.goals]))
  const issues = e.audit?.issues || []
  return <div className="w-reading">
    <div className="w-inline"><Badge status={e.status} /><span className="w-hint">작성 {e.by}{e.audit ? ` · 대조 ${e.audit.by}` : ''} · {date(e.created_at)}</span></div>
    <p className="w-notice">{e.notice}</p>
    <h4>뜻</h4><MathText className="w-prose-md">{e.statement_ko}</MathText>
    <h4>핵심 아이디어</h4><MathText className="w-prose-md">{e.idea}</MathText>
    {e.roadmap && <><h4>증명의 큰 그림</h4><MathText className="w-prose-md">{e.roadmap}</MathText></>}
    <details open={!compact}><summary>단계별 설명 {e.steps.length}단계{e.uncovered_lines.length > 0 && ` · 설명 없는 Lean 줄 ${e.uncovered_lines.length}개`}</summary>
      <ol className="w-steps">{e.steps.map((st, i) => { const issue = issues.filter(x => x.step === i); return <li key={i} className={st.anchored && !issue.length ? '' : 'w-step-flag'}>
        <MathText className="w-prose-md">{st.text}</MathText>
        <div className="w-inline"><span className={`w-badge ${st.anchored ? 'w-verified' : 'w-failed'}`}>{st.anchored ? `Lean ${st.lines[0]}${st.lines[1] !== st.lines[0] ? `–${st.lines[1]}` : ''}행 원문 대조 통과` : 'Lean 원문에서 찾지 못한 인용'}</span>{st.uses?.length > 0 && <span className="w-hint">사용: {st.uses.join(', ')}</span>}</div>
        <pre className="w-code-block w-step-code">{st.lean}</pre>
        {st.anchored && goals[st.lines[0]] && <details><summary>이 단계 전에 Lean이 보고한 목표</summary><pre className="w-diagnostic">{goals[st.lines[0]]}</pre></details>}
        {issue.map((x, j) => <p className="w-step-issue" key={j}>교차 검토 지적: {x.problem}</p>)}
      </li> })}</ol>
      {!e.lean_goals?.length && e.lean_goals_note && <p className="w-hint">{e.lean_goals_note}</p>}
    </details>
    {e.uncovered_lines.length > 0 && <><h4>설명이 다루지 않은 Lean 줄</h4><pre className="w-diagnostic">{e.uncovered_lines.map(u => `${u.line}행  ${u.text}`).join('\n')}</pre></>}
    {e.reader_checks?.length > 0 && <><h4>사람이 직접 확인할 점</h4><ul>{e.reader_checks.map((c, i) => <li key={i}><MathText className="w-prose-md">{c}</MathText></li>)}</ul></>}
    {e.audit ? <><h4>교차 검토 · {e.audit.by}</h4><p className="w-hint">{e.audit.statement_faithful ? '명제 번역 충실' : '⚠ 명제 번역에 문제 지적'} · {e.audit.faithful ? '단계 설명 충실' : '⚠ 단계 설명에 문제 지적'}</p>{issues.filter(x => x.step < 0).map((x, j) => <p className="w-step-issue" key={j}>{x.problem}</p>)}</>
      : <p className="w-hint">교차 검토를 하지 못했습니다{e.audit_error ? `: ${e.audit_error}` : ''}.</p>}
  </div>
}

// The researcher's reading of the whole verified result: verdict and conditions, the
// theorem, the lemmas bottom-up, then any verified node explained on its own.
function Reading({ project, busy, canRun, onExplain }) {
  const byId = Object.fromEntries(project.nodes.map(n => [n.id, n]))
  const report = project.proof_report
  const goal = byId.goal
  const verified = project.nodes.filter(n => n.status === 'verified' && n.kind !== 'case')
  const order = report ? report.order.filter(id => byId[id]) : []
  const others = verified.filter(n => n.explanation && !order.includes(n.id))
  const any = order.length > 0 || others.length > 0
  return <>
    <h2>사람이 읽는 증명</h2>
    <p className="w-hint">Lean이 통과시킨 형식 증명을 연구자가 손으로 확인할 수 있게 자연어로 옮깁니다. 목표 정리가 검증되면 실행 끝에 자동으로 만들고, 검증된 보조정리는 여기서 따로 만들 수 있습니다. 각 단계는 자신이 설명하는 Lean 원문을 인용하며, 인용은 검증된 증명과 기계로 대조합니다. Lean이 보고한 중간 목표를 함께 보여 주고, 다른 계열의 모델이 설명과 증명을 대조합니다. <b>설명은 검증 대상이 아닙니다.</b></p>
    <div className="w-inline">
      {goal?.status === 'verified' && <button className="w-primary" disabled={busy || !canRun} onClick={() => onExplain(null, !!report)}>{report ? '목표 증명 설명 다시 만들기' : '목표 증명 설명 만들기'}</button>}
      {any && <a className="w-secondary w-link-button" href={`${BASE}${ROOT}/projects/${project.id}/proof-report.md`}>Markdown 보고서 내려받기 ↗</a>}
    </div>
    {report && <section className="w-report">
      <div className="w-inline"><Badge status={report.conditional_on.length ? 'conditionally_verified' : 'verified'} /><Badge status={report.status} /><span className="w-hint">Lean {report.toolchain} · mathlib {report.mathlib} · 공리 {(report.axioms || []).join(', ') || '없음'}</span></div>
      {report.source_sha256 && <p className="w-hash">검증 파일 SHA-256 {report.source_sha256}</p>}
      {report.hypotheses.length > 0 && <p className="w-notice">가설로 둔 결과(여기서 증명하지 않음): {report.hypotheses.map(id => `${id}${byId[id]?.kind === 'certified' ? ' (계산 인증)' : ' (인용)'}`).join(', ')}. 이 결과들은 출처와 인증서를 따로 확인해야 합니다.</p>}
      {goal && <article className="w-reading-node"><span className="w-eyebrow">TARGET THEOREM</span><h3>{goal.title}</h3><pre className="w-code-block">{goal.statement}</pre><Explanation node={goal} /></article>}
      {order.filter(id => id !== 'goal').length > 0 && <h3>보조정리 · 증명 순서</h3>}
      {order.filter(id => id !== 'goal').map(id => <article className="w-reading-node" key={id}><span className="w-eyebrow">{id}</span><h3>{byId[id].title}</h3><pre className="w-code-block">{byId[id].statement}</pre><Explanation node={byId[id]} compact /></article>)}
    </section>}
    {others.length > 0 && <><h3>따로 설명한 검증된 명제</h3>{others.map(n => <article className="w-reading-node" key={n.id}><span className="w-eyebrow">{n.id}</span><h3>{n.title}</h3><pre className="w-code-block">{n.statement}</pre><Explanation node={n} compact /></article>)}</>}
    {!any && <p className="w-muted">{verified.length ? `검증된 명제 ${verified.length}개가 있습니다. 증명 작업대에서 명제를 골라 설명을 만들 수 있습니다.` : '아직 Lean 검증을 통과한 명제가 없습니다.'}</p>}
  </>
}

function NodeEditor({ node, project, busy, onAction, onExplain, canExplain }) {
  const [statement, setStatement] = useState(node.statement)
  const [proof, setProof] = useState(node.attempts.at(-1)?.proof || 'by\n  intro n\n  ring')
  const [ack, setAck] = useState(false)
  const latest = node.attempts.at(-1)
  const cited = node.kind === 'cited'
  const options = routes(node)
  const ready = options.some(r => r.depends_on.every(id => satisfied(project, id)))
  const missing = ready ? [] : options[0].depends_on.filter(id => !satisfied(project, id))
  return <section className="w-node-editor">
    <div className="w-section-heading"><div><span className="w-eyebrow">{node.id === 'goal' ? 'TARGET THEOREM' : node.id}</span><h2>{node.title}</h2></div><Badge status={node.status} /></div>
    <label className="w-field">Lean 명제
      <textarea className="w-code" rows={3} value={statement} onChange={e => setStatement(e.target.value)} disabled={busy || node.confirmed} spellCheck={false} />
    </label>
    {node.kind === 'case' ? <p className="w-hint">◇ 탐색용 특수한 경우 ({node.round}바퀴{node.origin !== 'ladder' ? ` · 아이디어 ${node.origin}의 추측` : ''}) · 자동으로 고정되며 목표 정리의 검증에는 쓰이지 않습니다.{node.why && ` ${node.why}`}</p>
      : node.confirmed ? <p className="w-hint">✓ 의미 확인 후 고정한 명제입니다. 이후 증명 시도에서 가정과 결론을 바꾸지 않습니다.</p> : <div className="w-review-box">
      <label className="w-check"><input type="checkbox" checked={ack} onChange={e => setAck(e.target.checked)} disabled={busy} />{cited ? '아래 인용 원문과 이 Lean 명제가 같은 내용이며 더 강하지 않은지(가정·예외 포함) 확인했습니다.' : '원래 문제의 가정·결론과 이 Lean 명제가 일치하는지 확인했습니다.'}</label>
      <button className="w-primary" disabled={busy || !ack || !statement.trim()} onClick={() => onAction(`/nodes/${node.id}/review`, { statement, confirmed: true, version: project.version })}>명제 확인 및 고정</button>
      <p className="w-hint">이 확인은 증명 완료 판정이 아닙니다. 고정 후 명제를 바꾸려면 새 프로젝트를 만드세요.</p>
    </div>}
    {node.alternatives?.length > 0 ? <div className="w-hint">계획별 선행 보조정리 (하나만 완성되면 됩니다){node.alternatives.map(a => <p key={a.plan}>{a.depends_on.every(id => satisfied(project, id)) ? '✓' : '·'} 계획 {tag(a.plan)}: {a.depends_on.join(', ') || '없음'}</p>)}</div>
      : node.depends_on.length > 0 && <p className="w-hint">의존하는 보조정리: {node.depends_on.join(', ')}{missing.length > 0 && ' · 선행 검증 필요'}</p>}
    {node.conditional_on?.length > 0 && <p className="w-notice">조건부 검증: 인용된 가정 {node.conditional_on.join(', ')}을(를) 가설로 둔 정리로 검증되었습니다. 이 가정들은 출처 논문의 결과이며 여기서 증명하지 않았습니다.</p>}
    {cited ? <><div className="w-divider" /><h3>출처</h3><p className="w-hint">인용된 가정은 출처 논문의 결과를 가설로 쓰는 명제입니다. 여기서 증명하지 않으며, 이를 쓰는 결과는 조건부로 검증됩니다.</p><Citation citation={node.citation} /></> : <>
    <div className="w-divider" />
    <div className="w-section-heading"><h3>증명 작업대</h3><span className="w-muted">{node.attempts.length}번 시도</span></div>
    {node.status === 'verified' ? <>
      <div className="w-section-heading"><h3>자연어 설명</h3><button className="w-text-button" disabled={busy || !canExplain} onClick={() => onExplain(node.id, !!node.explanation)}>{node.explanation ? '다시 만들기' : '설명 만들기'}</button></div>
      {node.explanation ? <Explanation node={node} compact /> : <p className="w-hint">검증된 증명을 사람이 확인할 수 있게 자연어로 옮깁니다. 이 명제가 쓰는 검증된 보조정리도 함께 설명합니다.</p>}
      <h3>검증된 Lean 증명</h3><pre className="w-code-block">{node.proof}</pre></> : <>
      <label className="w-field">직접 작성하거나 이전 후보를 수정하세요
        <textarea className="w-code" rows={7} value={proof} onChange={e => setProof(e.target.value)} disabled={busy} spellCheck={false} />
      </label>
      <div className="w-inline"><button className="w-secondary" disabled={busy || !node.confirmed || !!missing.length || !proof.trim()} onClick={() => onAction(`/nodes/${node.id}/verify`, { proof, version: project.version })}>Lean으로 검증</button><span className="w-hint">API 키 없이 사용 가능 · 검증 환경 필요</span></div>
    </>}
    {latest && <div className="w-last-result" aria-live="polite"><Badge status={latest.status} /><span>{latest.elapsed_seconds != null ? `${latest.elapsed_seconds}초` : '진행 중'}</span>{latest.source && <a href={`${BASE}${ROOT}/projects/${project.id}/nodes/${node.id}/source`}>Lean 파일 다운로드 ↗</a>}</div>}
    {node.sketches?.length > 0 && <Sketches sketches={node.sketches} />}
    {node.attempts.length > 0 && <div className="w-attempts"><h3>증명·검증 이력</h3>{[...node.attempts].reverse().map((attempt, i) => <details key={attempt.id} open={i === 0}>
      <summary><Badge status={attempt.status} /> <span>{attempt.model === 'manual' ? '직접 작성' : attempt.model} · {date(attempt.created_at)}</span></summary>
      {attempt.explanation && <MathText className="w-prose-md">{attempt.explanation}</MathText>}
      <pre className="w-code-block">{attempt.proof}</pre>
      {attempt.log && <pre className="w-diagnostic">{attempt.log}</pre>}
      {attempt.axioms && <p className="w-hint">사용 공리: {attempt.axioms.join(', ') || '없음 / 검사 결과 참조'}</p>}
      {attempt.source_sha256 && <p className="w-hash">SHA-256 {attempt.source_sha256}</p>}
      {attempt.toolchain && <p className="w-hint">{attempt.toolchain} · mathlib {attempt.mathlib}</p>}
      {node.status !== 'verified' && <button className="w-text-button" onClick={() => setProof(attempt.proof)} disabled={busy}>이 후보를 편집기로 가져오기</button>}
    </details>)}</div>}
    </>}
  </section>
}

export default function App() {
  const [legacy, setLegacy] = useState(false)
  const [projects, setProjects] = useState([])
  const [project, setProject] = useState(null)
  const [status, setStatus] = useState(null)
  const [verifier, setVerifier] = useState(null)
  const [draft, setDraft] = useState({ title: '', problem: '', assumptions: '', formal_statement: '' })
  const [selectedNode, setSelectedNode] = useState('goal')
  const [tab, setTab] = useState('proof')
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  const [writer, setWriter] = useState('claude')
  const [critic, setCritic] = useState('gpt')
  const [attempts, setAttempts] = useState(3)
  const [seconds, setSeconds] = useState(300)
  const [chains, setChains] = useState(1)
  const [engine, setEngine] = useState('sketch')
  const [plans, setPlans] = useState(3)
  const [parallelNodes, setParallelNodes] = useState(3)
  const [crossCritique, setCrossCritique] = useState(true)
  const [directFirst, setDirectFirst] = useState(true)
  const [costCap, setCostCap] = useState(0)
  const [memory, setMemory] = useState(null)
  const [filler, setFiller] = useState(fillers[0][0])
  const [query, setQuery] = useState('')
  const view = useRef(0)
  const activeId = useRef(null)
  const running = isRunning(project)
  const busy = pending || running
  const refreshList = useCallback(async () => { setProjects(await api(`${ROOT}/projects`)) }, [])
  const refreshStatus = useCallback(async () => {
    const [s, v, m] = await Promise.all([api('/api/status'), api(`${ROOT}/verifier`), api(`${ROOT}/experience`).catch(() => null)])
    setStatus(s); setVerifier(v); setMemory(m)
    setWriter(previous => s.models.some(m => m.id === previous) ? previous : s.models[0]?.id)
    setCritic(previous => s.models.some(m => m.id === previous) ? previous : s.models.at(-1)?.id)
  }, [])
  useEffect(() => {
    Promise.resolve().then(() => Promise.all([refreshList(), refreshStatus()])).catch(e => setError(`서버 연결을 확인하세요. ${e.message}`))
  }, [refreshList, refreshStatus])
  useEffect(() => {
    if (!running) return
    let disposed = false
    const id = project.id
    let timer
    async function poll() {
      try {
        const p = await api(`${ROOT}/projects/${id}`)
        if (!disposed && activeId.current === id) {
          setProject(p)
          await refreshList()
          if (!isRunning(p)) await refreshStatus()
        }
      } catch (e) { if (!disposed) setError(e.message) }
      if (!disposed) timer = setTimeout(poll, 1500)
    }
    timer = setTimeout(poll, 1000)
    return () => { disposed = true; clearTimeout(timer) }
  }, [project?.id, running, refreshList, refreshStatus])

  async function openProject(id) {
    const token = ++view.current
    activeId.current = id
    setError(''); setPending(true)
    try {
      const p = await api(`${ROOT}/projects/${id}`)
      if (token !== view.current) return
      setProject(p); setSelectedNode('goal'); setTab('proof')
    } catch (e) { if (token === view.current) setError(e.message) }
    finally { if (token === view.current) setPending(false) }
  }
  function newProject() {
    view.current++; activeId.current = null
    setProject(null); setPending(false); setError(''); setTab('proof')
  }
  async function create(e) {
    e.preventDefault()
    const token = view.current
    setPending(true); setError('')
    try {
      const p = await post(`${ROOT}/projects`, draft)
      await refreshList()
      if (token !== view.current) return
      activeId.current = p.id; setProject(p); setSelectedNode('goal')
    } catch (e) { if (token === view.current) setError(e.message) }
    finally { if (token === view.current) setPending(false) }
  }
  async function action(path, body) {
    const token = view.current
    const id = project.id
    setPending(true); setError('')
    try {
      const p = await post(`${ROOT}/projects/${id}${path}`, body)
      await refreshList()
      if (token === view.current) setProject(p)
    } catch (e) {
      if (token === view.current) {
        setError(e.message)
        try { const p = await api(`${ROOT}/projects/${id}`); if (token === view.current) setProject(p) } catch { /* preserve last snapshot */ }
      }
    } finally { if (token === view.current) setPending(false) }
  }
  async function exportProject() {
    try {
      const data = await api(`${ROOT}/projects/${project.id}/export`)
      const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' }))
      const a = document.createElement('a'); a.href = url; a.download = `council-${project.id}.json`; a.click()
      setTimeout(() => URL.revokeObjectURL(url), 1000)
    } catch (e) { setError(e.message) }
  }
  const node = project?.nodes.find(n => n.id === selectedNode) || project?.nodes[0]
  const totalCalls = project?.runs.reduce((sum, r) => sum + r.calls.length, 0) || 0
  const verified = project?.nodes.filter(n => n.status === 'verified').length || 0
  const hasLive = status?.models.some(usable)
  const hasGoal = project?.nodes.some(n => n.id === 'goal')
  const runConfig = { writer, critic, max_attempts: attempts, max_seconds: seconds, chains, search_writers: status?.models.filter(usable).map(m => m.id) || [], engine, fill_model: filler, plans, parallel_nodes: parallelNodes, cross_critique: crossCritique, direct_first: directFirst, max_cost_usd: costCap || null }
  const explainProof = (target, force) => action('/explain', { writer, critic, target, force, max_cost_usd: costCap || null })
  if (legacy) return <><div className="w-legacy-bar"><button onClick={() => setLegacy(false)}>← 수학 연구실로 돌아가기</button></div><LegacyCouncil /></>

  return <div className="w-app">
    <aside className="w-sidebar">
      <a className="w-brand" href="#" onClick={e => { e.preventDefault(); newProject() }}><span className="w-mark">∴</span><span>Council<small>MATHEMATICS LAB</small></span></a>
      <button className="w-new" onClick={newProject}>＋ 새 연구 프로젝트</button>
      <div className="w-nav-label">연구 노트 <span>{projects.length}</span></div>
      <nav className="w-project-list" aria-label="연구 프로젝트">
        {!projects.length && <p className="w-empty-nav">첫 번째 문제를 기록하고<br />증명을 탐색해 보세요.</p>}
        {projects.map(p => <button key={p.id} className={`w-project-link ${project?.id === p.id ? 'active' : ''}`} onClick={() => openProject(p.id)}><span>{p.title}</span><Badge status={p.status} /></button>)}
      </nav>
      <div className="w-sidebar-bottom">{memory && <p className="w-memory" title="이전 실행에서 Lean이 받아들인 빈칸 풀이, 막힌 빈칸, 명제별 탐색 결과, 계획별 성과. 비슷한 목표를 만나면 다시 씁니다.">경험 기억 · 닫은 빈칸 {memory.closer} · 막힌 빈칸 {memory.dead_end} · 명제 {memory.node} · 계획 {memory.plan}</p>}<p>아이디어는 다양하게.<br />증명은 검증 가능하게.</p><button className="w-text-button" onClick={() => setLegacy(true)}>자연어 풀이 모드 (교차 검증) ↗</button></div>
    </aside>
    <main className="w-main">
      <header className="w-topbar"><span>연구 공간 <span className="w-slash">/</span> {project ? '증명 프로젝트' : '새로운 문제'}</span><div className="w-verifier"><span className={`w-dot ${verifier?.available ? 'on' : ''}`} />{verifier?.available ? 'Lean 검증기 연결됨' : 'Lean 검증기 미연결'}<button aria-label="연결 상태 새로고침" onClick={() => refreshStatus().catch(e => setError(e.message))}>↻</button></div></header>
      <div className="w-content">
        {error && <div role="alert" className="w-error">{error}<button onClick={() => setError('')} aria-label="오류 닫기">×</button></div>}
        {!project ? <div className="w-welcome">
          <span className="w-eyebrow">FROM CONJECTURE TO PROOF</span><h1>좋은 질문에서,<br /><em>검증 가능한 증명으로.</em></h1>
          <p className="w-intro">문제를 명확히 정의하고, 보조정리로 나누고, 한 단계씩 검증하세요.<br />Council이 전략과 반론을 기록하며 증명 탐색을 돕습니다.</p>
          <div className="w-workflow"><span><b>01</b> 문제 정의</span><i>→</i><span><b>02</b> 전략·보조정리</span><i>→</i><span><b>03</b> 증명·검증</span></div>
          <form className="w-create" onSubmit={create}>
            <div className="w-section-heading"><h2>어떤 문제를 연구할까요?</h2><button type="button" className="w-text-button" disabled={pending} onClick={() => setDraft(sample)}>예제 불러오기 ↗</button></div>
            <label className="w-field">프로젝트 이름 <span className="w-optional">선택</span><input maxLength={200} value={draft.title} onChange={e => setDraft({ ...draft, title: e.target.value })} placeholder="예: 연속한 두 자연수의 곱" /></label>
            <label className="w-field">증명할 문제<textarea required maxLength={12000} rows={4} value={draft.problem} onChange={e => setDraft({ ...draft, problem: e.target.value })} placeholder="대상, 조건, 증명하려는 결론을 구체적으로 적어주세요." /></label>
            <label className="w-field">정의와 가정 <span className="w-optional">선택</span><textarea rows={2} maxLength={6000} value={draft.assumptions} onChange={e => setDraft({ ...draft, assumptions: e.target.value })} placeholder="변수의 범위, 사용할 정의, 추가 조건" /></label>
            <details className="w-advanced" open={!!draft.formal_statement}><summary>Lean 명제를 직접 입력하기</summary><label className="w-field">한 줄의 명제 · 아직 증명은 입력하지 않습니다<input className="w-code" value={draft.formal_statement} onChange={e => setDraft({ ...draft, formal_statement: e.target.value })} placeholder="∀ n : ℕ, n + 0 = n" maxLength={6000} /></label></details>
            <div className="w-create-footer"><span className="w-hint">프로젝트를 만든 뒤 실행 예산을 설정합니다.</span><button className="w-primary" disabled={pending || !draft.problem.trim()}>{pending ? '저장 중…' : '연구 프로젝트 만들기 →'}</button></div>
          </form>
          <p className="w-footnote">모델의 제안은 미검증입니다. 형식 검증은 고정한 명제에 한해 판정하며, 난제 해결이나 결과의 독창성을 보장하지 않습니다.</p>
        </div> : <>
          <div className="w-project-header"><div><span className="w-eyebrow">RESEARCH NOTE</span><h1>{project.title}</h1><Badge status={running ? 'running' : project.status} /></div><button className="w-secondary" onClick={exportProject}>기록 내보내기 ↗</button></div>
          <section className="w-problem"><h2>문제</h2><p className="w-prose">{project.problem}</p>{project.assumptions && <><h3>정의와 가정</h3><p className="w-prose w-muted">{project.assumptions}</p></>}</section>
          <div className="w-stats"><div><strong>{verified}<small> / {project.nodes.length}</small></strong><span>형식 검증된 명제</span></div><div><strong>{project.nodes.reduce((s, n) => s + n.attempts.length, 0)}</strong><span>누적 증명 시도</span></div><div><strong>{totalCalls}</strong><span>누적 모델 호출</span></div><div><strong>{project.runs.reduce((s, r) => s + (r.reported_tokens || 0), 0).toLocaleString()}</strong><span>보고된 토큰 · 일부 누락 가능</span></div></div>
          <section className="w-controls" aria-label="탐색 설정">
            <label>증명·전략 모델<select value={writer} onChange={e => setWriter(e.target.value)} disabled={busy}>{status?.models.map(m => <option key={m.id} value={m.id}>{seatLabel(m)}</option>)}</select></label>
            <label>반론 모델<select value={critic} onChange={e => setCritic(e.target.value)} disabled={busy}>{status?.models.map(m => <option key={m.id} value={m.id}>{seatLabel(m)}</option>)}</select></label>
            <label>최대 증명 시도<select value={attempts} onChange={e => setAttempts(Number(e.target.value))} disabled={busy}>{[1, 2, 3, 4, 5].map(n => <option key={n} value={n}>{n}회</option>)}</select></label>
            <label title="한 보조정리를 여러 경로로 동시에 탐색합니다. 스케치 엔진에서는 경로마다 다른 전략의 스케치를 하나씩 씁니다. 경로마다 키가 있는 모델이 번갈아 증명을 쓰고, Lean을 처음 통과하면 모두 멈춥니다. 경로 수만큼 호출과 비용이 늘어납니다.">탐색 폭<select value={chains} onChange={e => setChains(Number(e.target.value))} disabled={busy}>{[1, 2, 3, 4, 6, 8].map(n => <option key={n} value={n}>{n === 1 ? '1개 경로' : `${n}개 경로 · 병렬`}</option>)}</select></label>
            {!hasGoal ? <><label title="같은 목표로 가는 서로 다른 계획을 동시에 세웁니다. 계획마다 다른 관점과, 키가 있으면 다른 모델을 씁니다.">계획 수<select value={plans} onChange={e => setPlans(Number(e.target.value))} disabled={busy}>{[1, 2, 3, 4].map(n => <option key={n} value={n}>{n}개</option>)}</select></label>
              {plans > 1 && <label title="각 계획을 다른 모델이 비판하고(완성 가능성 점수·치명적 문제·조언), 작성한 모델이 그 비판과 다른 계획을 보고 고칩니다. 계획마다 호출이 2번 늘어납니다.">교차 비판<select value={crossCritique ? 'on' : 'off'} onChange={e => setCrossCritique(e.target.value === 'on')} disabled={busy}><option value="on">비판 후 수정</option><option value="off">끄기</option></select></label>}</>
              : <label title="준비된 명제를 동시에 몇 개까지 탐색할지 정합니다. 많을수록 빠르지만 호출이 동시에 늘어납니다.">동시 명제<select value={parallelNodes} onChange={e => setParallelNodes(Number(e.target.value))} disabled={busy}>{[1, 2, 3, 4, 6, 8].map(n => <option key={n} value={n}>{n}개</option>)}</select></label>}
            <label title="스케치 후 채우기: 자연어 증명과 빈칸 있는 Lean 뼈대를 쓰고, 빈칸을 자동화 → 채우기 모델 → 분해 순으로 동시에 닫습니다.">증명 엔진<select value={engine} onChange={e => setEngine(e.target.value)} disabled={busy}><option value="sketch">스케치 후 채우기</option><option value="whole">증명 전체 쓰기</option></select></label>
            {engine === 'sketch' && <label>빈칸 채우기 모델<select value={filler} onChange={e => setFiller(e.target.value)} disabled={busy}>{fillers.map(([v, t]) => <option key={v} value={v}>{t}</option>)}</select></label>}
            <label title="명제마다 계획·반론 검토·스케치 전에 증명·전략 모델이 바로 증명해 봅니다(Lean 오류를 보고 한 번 더). 쉬운 보조정리는 여기서 1~2회 호출로 끝나고, 실패하면 그 기록을 들고 무거운 탐색으로 넘어갑니다.">먼저 바로 풀기<select value={directFirst ? 'on' : 'off'} onChange={e => setDirectFirst(e.target.value === 'on')} disabled={busy}><option value="on">켜기</option><option value="off">끄기</option></select></label>
            <label title="이번 실행의 예상 비용(공개 단가 기준)이 한도에 닿으면 멈춥니다. 완료된 작업은 보존됩니다.">비용 한도<select value={costCap} onChange={e => setCostCap(Number(e.target.value))} disabled={busy}><option value={0}>없음</option>{[1, 3, 10, 30].map(n => <option key={n} value={n}>US$ {n}</option>)}</select></label>
            <label>실행 시간<select value={seconds} onChange={e => setSeconds(Number(e.target.value))} disabled={busy}><option value={120}>2분</option><option value={300}>5분</option><option value={900}>15분</option><option value={1800}>30분</option><option value={3600}>1시간</option><option value={7200}>2시간</option></select></label>
            {running ? <button className="w-stop" disabled={pending} onClick={() => action('/stop')}>■ 중단</button> : <button className="w-primary" disabled={busy || !hasLive || ['verified', 'conditionally_verified'].includes(project.status)} onClick={() => action('/run', runConfig)}>{hasGoal ? '증명 탐색 재개 →' : '전략·명제 제안 →'}</button>}
          </section>
          {!hasLive && <p className="w-notice">모델 API 키가 없어 자동 탐색은 비활성화되어 있습니다. 명제를 직접 입력한 프로젝트에서 수동 증명 검증을 사용할 수 있습니다.</p>}
          {verifier && !verifier.available && <p className="w-notice">{verifier.reason} 자동 전략 제안과 프로젝트 저장은 사용할 수 있습니다.</p>}
          {running && <div className="w-progress" role="status"><span className="w-pulse" />{project.events.at(-1)?.text || '연구를 시작하고 있습니다.'}<span>완료된 단계는 자동 저장됩니다.</span></div>}
          <div className="w-tabs" role="tablist" aria-label="프로젝트 상세">{[['proof', '증명 작업대'], ['reading', '자연어 증명'], ['strategy', '전략과 반론'], ['explore', '탐색·아이디어'], ['sources', '선행 연구'], ['activity', '실행 기록']].map(([id, text]) => <button key={id} role="tab" aria-selected={tab === id} aria-controls={`panel-${id}`} id={`tab-${id}`} onClick={() => setTab(id)}>{text}</button>)}</div>
          <section role="tabpanel" id={`panel-${tab}`} aria-labelledby={`tab-${tab}`}>
            {tab === 'proof' && (project.nodes.length ? <div className="w-proof-grid"><nav className="w-node-list" aria-label="명제 의존관계"><h3>증명 구조</h3>{[...project.nodes.filter(n => n.kind !== 'case'), ...project.nodes.filter(n => n.kind === 'case')].map(n => <button className={node?.id === n.id ? 'active' : ''} key={n.id} onClick={() => setSelectedNode(n.id)}><span>{n.id === 'goal' ? '◎' : n.kind === 'case' ? '◇' : '↳'} {n.title}</span><span className="w-inline"><Badge status={n.status} />{project.plans?.length > 1 && <small>계획 {(n.plans || ['a']).map(tag).join('·')}</small>}</span>{!n.alternatives && n.depends_on.length > 0 && <small>← {n.depends_on.join(', ')}</small>}</button>)}<p className="w-hint">준비된 명제를 동시에 탐색하고, 보조정리가 검증되면 그에 의존하는 명제도 같은 실행에서 이어서 탐색합니다.</p></nav><NodeEditor key={`${project.id}-${node.id}-${node.statement}`} node={node} project={project} busy={busy} onAction={action} onExplain={explainProof} canExplain={hasLive} /></div> : <div className="w-empty"><span>∴</span><h2>첫 증명 전략을 세워보세요.</h2><p>위에서 전략·명제 제안을 실행하면 목표 명제와 필요한 보조정리를 제안합니다.<br />제안된 명제를 확인하고 고정한 뒤 증명 탐색을 시작할 수 있습니다.</p></div>)}
            {tab === 'strategy' && <div className="w-tab-content">{project.plans?.length > 1 && <Plans project={project} />}{project.plan && <><h2>문제 해석</h2><MathText className="w-prose-md">{project.plan.interpretation}</MathText><h2>접근 전략</h2>{project.plan.strategies.map((s, i) => <div className="w-strategy" key={i}><span>0{i + 1}</span><MathText className="w-prose-md">{s}</MathText></div>)}<h2>남은 공백 · 제안 시점</h2><ul>{project.plan.gaps.map((g, i) => <li key={i}>{g}</li>)}</ul></>}<h2>반론과 검토 의견</h2><p className="w-hint">모델의 의견이며, 반례나 증명이 검증되었다는 뜻은 아닙니다.</p>{!project.reviews.length && <p className="w-muted">아직 검토 의견이 없습니다.</p>}{project.reviews.map((r, i) => <article className="w-review" key={i}><small>{r.model} · {date(r.time)}{r.target && ` · ${r.target}`}</small><MathText className="w-prose-md">{r.text}</MathText></article>)}</div>}
            {tab === 'reading' && <div className="w-tab-content"><Reading project={project} busy={busy} canRun={hasLive} onExplain={explainProof} /></div>}
            {tab === 'explore' && <div className="w-tab-content"><Explore project={project} busy={busy} canRun={hasLive} onRun={cases => action('/explore', { ...runConfig, max_attempts: Math.min(attempts, 2), max_seconds: Math.max(seconds, 900), cases })} /></div>}
            {tab === 'sources' && <div className="w-tab-content"><Survey project={project} busy={busy} canRun={hasLive} onRun={(max_papers, reader_model) => action('/survey', { model: writer, reader_model, max_papers, max_seconds: Math.min(7200, 900 + max_papers * 180) })} /><h2>관련 문헌 찾기</h2><p className="w-hint">Crossref에서 실제 제목과 DOI를 검색합니다. 본문 검토와 정리의 적용 가능성 확인은 별도로 필요합니다.</p><form className="w-search" onSubmit={e => { e.preventDefault(); action('/literature', { query }) }}><input aria-label="문헌 검색어" placeholder="정리 이름 또는 영문 연구 키워드" value={query} onChange={e => setQuery(e.target.value)} maxLength={500} /><button className="w-primary" disabled={busy || query.trim().length < 2}>검색·저장</button></form>{!project.sources.length && <p className="w-muted">저장된 문헌이 없습니다.</p>}{project.sources.map(s => <article className="w-source" key={s.doi}><a href={s.url} target="_blank" rel="noreferrer">{s.title} ↗</a><p>Crossref · DOI {s.doi}</p><span className="w-badge">서지 정보 확인 · 본문 미검토</span></article>)}</div>}
            {tab === 'activity' && <div className="w-tab-content"><h2>실행과 자원 사용</h2><p className="w-hint">모델 호출은 설정한 출력 토큰 한도와 시간 예산으로 제한합니다. 예상 비용은 공개 단가표 기준 추정치이며 실제 청구액과 다를 수 있습니다.</p>{[...project.runs].reverse().map(r => <details className="w-run" key={r.id}><summary><Badge status={r.status} /> {date(r.started_at)} · {r.calls.length}회 호출 · {r.elapsed_seconds ?? '진행 중'}{r.elapsed_seconds != null ? '초' : ''}{r.estimated_cost_usd != null && ` · 예상 US$ ${r.estimated_cost_usd.toFixed(2)}`}</summary><p className="w-hint">예산: {r.config.max_attempts}회 증명 시도{r.config.chains > 1 ? ` × ${r.config.chains}개 경로` : ''} / {r.config.max_seconds}초 · 목표: {r.kind === 'survey' ? '선행 연구 조사' : r.kind === 'explain' ? `자연어 설명${r.config.target ? ' · ' + r.config.target : ''}` : r.kind === 'explore' ? `탐색 ${r.targets?.length ? '· ' + r.targets.join(', ') : ''}` : r.targets?.length ? r.targets.join(', ') : r.target || (r.kind === 'manual' ? '수동 검증' : '전략 설계')}</p>{r.calls.map((c, i) => <details key={i}><summary>{c.usage?.[0]?.model || c.model} · {c.role} · {c.status}</summary><pre className="w-diagnostic">{c.output || c.error || '응답 대기 중'}</pre></details>)}</details>)}<h2>활동 기록</h2><ol className="w-timeline">{[...project.events].reverse().map((e, i) => <li key={i}><span>{date(e.time)}</span><p>{e.text}</p></li>)}</ol></div>}
          </section>
        </>}
      </div>
    </main>
  </div>
}
