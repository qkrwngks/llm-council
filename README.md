# Council · 수학 난제 풀이

여러 최상위 추론 모델(Claude Opus 5.5, GPT-6 Astra, Gemini 4 Argon)이 수학 문제를 함께 푸는 웹앱입니다.
모드는 두 가지입니다.

| 모드 | 하는 일 | 정답 보증 |
|---|---|---|
| **수학 연구실 (Lean)** — 기본 화면 | 문제 → 형식 명제·보조정리 설계(+독립 역번역 대조, CPU 수치 반례 선별) → 반론 → Mathlib 정리 검색 + 실패 유형별 전략 선택 → 증명 생성·수정(calc 부등식 사슬 지원) → **Lean 4 + Mathlib 커널 검증** | 기계 검증. 고정한 명제에 한해 증명이 맞음을 보증 |
| **자연어 풀이** — 사이드바 하단 "자연어 풀이 모드" | 독립 풀이 → 익명 교차 검증 → 반박된 풀이 수정 → 의장이 통과한 풀이를 **선택** | 모델 간 상호 검증. 강하지만 보증은 아님 |

## 자연어 풀이 파이프라인

1. **독립 풀이**: 키가 있는 모든 모델이 병렬로 풉니다. 모델마다 시작 전략(대수적 / 작은 경우 실험 / 불변량·귀류법 / 조합적)을 다르게 줍니다. 각 모델은 제공사 샌드박스에서 **Python을 실행**해 계산을 검산하고 반례를 찾을 수 있습니다. 이 컴퓨터에서는 코드가 실행되지 않습니다. 최종 답은 `\boxed{}`로 받습니다.
2. **교차 검증**: 풀이 하나마다 *다른* 모델들이 각각 따로 심사합니다(1:1 호출이라 긴 증명도 집중해서 봅니다). 인용한 정리의 가정, 경계·퇴화 경우, 한정사 순서, 계산 재현을 확인해 "처음 틀린 단계"를 지목하고 `correct / minor_gap / incomplete / wrong`으로 판정합니다.
3. **수정**: 검증을 통과한 풀이가 하나도 없으면, 심사 의견을 작성자에게 돌려주고 다시 쓰게 한 뒤 재심사합니다. 횟수는 `COUNCIL_REPAIR_ROUNDS`로 정합니다.
4. **의장**: 풀이를 섞지 않고, 검증을 통과한 풀이 하나를 골라 다듬습니다. 통과한 풀이가 없으면 "미해결"과 남은 공백을 밝힙니다.
5. **최종 검증**: 의장이 새로 쓴 정리본을 다른 모델이 한 번 더 심사하고, 오류가 나오면 의장이 한 번 고칩니다.

진행 상황은 단계별로 스트리밍되고(`POST /api/council/stream`, NDJSON), 패널별 풀이와 심사 결과 표를 펼쳐 볼 수 있습니다. 수식은 KaTeX로 렌더링합니다.

## 실행

```bash
# 백엔드
cd backend
python3.13 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env          # 키 입력 (아래 "구매 안내")
.venv/bin/uvicorn main:app --port 8000

# 프론트엔드
cd frontend
npm install
npm run dev                   # http://localhost:5173
```

키가 없는 모델은 패널에서 빠집니다. 키가 하나도 없으면 전체 흐름을 mock 응답으로 시험할 수 있습니다.
키를 넣거나 바꾼 뒤에는 백엔드를 재시작하세요.

### Lean 검증기 (수학 연구실 모드용, 무료)

Docker 엔진이 필요합니다. 이 머신에는 Colima가 설치되어 있습니다(Docker Desktop도 무방).
Colima는 재부팅 후 자동으로 켜지지 않으므로 `colima start`로 시작하세요 — 아래 마운트 설정은
`~/.colima`에 저장되어 있어 다시 지정할 필요가 없습니다. 최초 설정은 다음과 같았습니다.

```bash
brew install colima docker
# /private/... 마운트가 필수: 검증기가 macOS 임시 폴더에 쓴 증명 파일을 컨테이너가 읽습니다.
colima start --cpu 4 --memory 8 --disk 30 --mount "$HOME:w" --mount /private/var/folders:r --mount /private/tmp:r
```

이미지는 한 번만 빌드합니다. Mathlib 캐시를 내려받느라 수십 분 걸리고 디스크도 10GB 이상 필요합니다.

```bash
docker build -t council-lean:4.19.0 backend/lean
# 상주형 검증 작업자(선택, 약 2분): Mathlib을 한 번만 불러 두고 검사당 ~7초 → ~0.2–0.8초
docker build -f backend/lean/Dockerfile.repl -t council-lean-repl:4.19.0 backend/lean
cd backend && .venv/bin/python council_bench.py --fixtures --problems benchmarks/small_theorems.json   # 20개 모두 ✓ 확인
# 부등식 세트(calc 사슬 포함)도 검증하려면:
.venv/bin/python council_bench.py --fixtures --problems benchmarks/inequalities.json
```

작업자 이미지가 있으면 Lean 검사는 상주 작업자(`COUNCIL_LEAN_WORKERS`, 기본 2개, 각 약 1.8GB)가
먼저 맡고, 실패 판정은 그대로 쓰되 **성공은 매번 기존 일회성 검사로 다시 확인한 뒤에만** 검증됨으로
기록합니다. 작업자를 끄려면 `COUNCIL_LEAN_REPL=0`.

빌드 후 정리 검색 인덱스를 한 번 만들어 두면, 증명 모델이 Mathlib 정리 이름을 기억에
의존하지 않고 실제 명제를 검색해 사용합니다 (14만여 개, 약 109MB).

```bash
mkdir -p /tmp/mathlib4-src
docker run --rm council-lean:4.19.0 tar -cf - -C /opt/mathlib Mathlib lean-toolchain .git | tar -xf - -C /tmp/mathlib4-src
PYTHONPATH=backend backend/.venv/bin/python backend/theorem_retrieval.py index --mathlib /tmp/mathlib4-src --output backend/lean/theorem-index.json
```

화면 우상단의 "Lean 검증기 연결됨"이 켜지면 준비된 것입니다.

## 구매 안내 — 키만 넣으면 동작

| 무엇 | 어디서 | 넣을 곳 | 필요성 |
|---|---|---|---|
| **Anthropic API 크레딧** | console.anthropic.com → Billing에서 크레딧 충전 → API Keys | `ANTHROPIC_API_KEY` | 강력 추천. 기본 의장이고 Lean 연구실의 기본 증명 모델 |
| **OpenAI API 크레딧** | platform.openai.com → Billing에서 충전 → API keys | `OPENAI_API_KEY` | 추천. GPT-6 Astra |
| **Google Gemini API 유료 등급** | aistudio.google.com/apikey에서 키 발급 + Cloud 결제 계정 연결 | `GOOGLE_API_KEY` | 추천. Gemini 4 Argon. 무료 등급은 한도가 매우 낮음 |

- **ChatGPT Plus, Claude Pro/Max, Gemini Advanced 같은 채팅 구독은 API 사용권이 아닙니다.** 위 개발자 콘솔에서 따로 결제해야 합니다.
- 구매가 필요 없는 것: Docker Desktop(개인 사용 무료), Lean과 Mathlib, Crossref 문헌 검색, Groq(무료 대안), Mac 로컬 학습(MLX).
- **세 개를 모두 넣는 것을 권장합니다.** 서로 다른 회사의 모델일수록 실수가 겹치지 않아 교차 검증이 의미를 가집니다. 하나만 넣으면 자기 풀이를 자기가 심사합니다.

### 비용 감각 (2026년 11월 기준, 100만 토큰당 입력/출력 가격)

| 모델 | 가격 | 비고 |
|---|---|---|
| Claude Opus 5.5 | $4 / $20 | |
| GPT-6 Astra | $10 / $50 | 추론 토큰은 출력 가격으로 과금 |
| Gemini 4 Argon | $2 / $10 | 11월 30일까지 프로모션, 12월부터 $4 / $20 |

모델 3개 기준 자연어 풀이 1회는 모델 호출 약 11~29회입니다(풀이 3 + 1:1 심사 6 + 필요하면 수정 라운드마다 수정 3 + 재심사 6 + 의장 1 + 최종 검증 1 + 필요하면 의장 수정 1).
고난도 문제에서는 호출 하나가 수만 토큰을 생각하므로 **문제 1개에 대략 $10~$60**(추정)가 듭니다.
각 콘솔에서 월 사용 한도(spend limit)를 꼭 설정하세요. 제공사 코드 실행 도구는 별도 과금될 수 있습니다.

## 품질과 비용 조절 (`backend/.env`)

| 변수 | 기본값 | 설명 |
|---|---|---|
| `CLAUDE_EFFORT` | `high` | 더 강하게 하려면 `xhigh`/`max` (더 느리고 비쌈) |
| `OPENAI_REASONING_EFFORT` | `medium` | |
| `GEMINI_THINKING_LEVEL` | `high` | |
| `COUNCIL_SAMPLES_PER_MODEL` | `1` | 모델마다 독립 풀이 수(1~4). 늘리면 탐색 폭과 답 다수결이 강해지고 비용은 배수로 증가 |
| `COUNCIL_REPAIR_ROUNDS` | `2` | 늘리면 어려운 문제에서 더 끈질기게 수정, 비용도 증가 |
| `COUNCIL_MAX_OUTPUT_TOKENS` | `64000` | 긴 증명이 잘리면 늘리기(Claude/GPT 최대 128000) |
| `COUNCIL_CALL_TIMEOUT` | `3600` | 호출 1회 제한 시간(초). `max` 추론은 수십 분 걸릴 수 있음 |
| `COUNCIL_CODE_TOOLS` | `1` | `0`이면 Python 실행 도구 끔 |
| `*_MODEL` | 위 표의 모델 | 새 모델이 나오면 코드 수정 없이 교체 |

Lean 연구실의 실행 시간 예산은 화면에서 최대 2시간까지 고를 수 있습니다. "비용 한도"를 고르면
실행의 예상 비용(공개 단가 기준)이 한도에 닿는 순간 멈추며, 완료된 작업은 보존됩니다.

## Council이 모델을 더 잘 쓰게 하는 장치

- **교차 비판** (계획 2개 이상): 각 계획을 다른 좌석의 모델이 비판합니다(완성 가능성 점수, 치명적 문제,
  의심되는 보조정리, 조언). 작성한 모델은 그 비판과 다른 계획을 보고 계획을 고칩니다. 비판 점수는 진행률이
  같을 때 탐색 순서를 정합니다. 키가 하나뿐이면 같은 모델이 새 맥락에서 비판합니다.
- **경험 기억** (`backend/experience.py`): Lean이 받아들인 빈칸 풀이, 막힌 빈칸과 그 오류, 명제별 탐색 결과,
  계획별 성과를 저장합니다. 비슷한 목표(변수 이름만 다른 목표는 같은 것으로 봄)를 만나면 이전 풀이를 이름을
  바꿔 자동화 후보로 먼저 시도하고(Lean이 다시 검사), 막혔던 시도와 이전 전략을 모델에게 보여 줍니다.
- **특수한 경우 사다리와 아이디어 장부** ("탐색·아이디어" 탭): 한 바퀴마다 쉬운 경우를 제안 → 수치 반례 검사 →
  Lean 증명 → 증명된·막힌 경우에서 기법·장애물·추측을 읽음 → 다른 모델이 아이디어 검토 → 추측을 다음 바퀴의
  경우로 올립니다. 탐색 경우는 목표 정리의 의존관계나 검증 판정에 쓰이지 않습니다.
- **빈칸 자동화의 증명 상태 실행**: 자동화 전술을 파일 재검사 없이 빈칸의 증명 상태에 바로 보냅니다(전술당 수십 밀리초).

## 효과 측정 (`backend/council_bench.py`)

같은 모델·같은 문제·같은 비용/시간 한도로 "모델 단독(+Lean 오류 피드백)"과 "Council 파이프라인"을 비교합니다.
문제는 `backend/benchmarks/council_v1.json`(쉬움 6 · 보통 10 · 어려움 6 · 최전선 2, 모든 명제가 Lean에서
성립하는 형태로 정리됨을 `--check`로 확인).

```sh
cd backend
.venv/bin/python council_bench.py --check --tiers easy,medium,hard,frontier   # 명제 확인, API 없음
.venv/bin/python council_bench.py --tiers easy,medium --budget 1              # 최대 비용만 출력
.venv/bin/python council_bench.py --tiers easy,medium --budget 1 --spend      # 실제 실행 (API 비용 발생)
.venv/bin/python council_bench.py --report benchmarks/results/council_bench.json
```

벤치마크는 계획된 보조정리를 사람 대신 자동으로 고정합니다(목표 명제는 고정이므로 목표 검증은 그대로 유효).
경험 기억은 실행마다 별도 DB(`<output>.db`)에 쌓입니다. 같은 `--db`로 두 번 돌리면 첫 회에서 배운 효과를 잴 수 있습니다.

## 구조

```
backend/
  models.py              제공사별 호출 (추론 모드, 스트리밍, 코드 도구, fallback)
  orchestrator.py        자연어 풀이: 풀이 → 교차 검증 → 수정 → 선택
  proof_orchestrator.py  Lean 연구실: 명제 설계 → 반론 → 증명·수정 루프
  lean_runner.py         격리된 Docker 컨테이너에서 Lean 검증 (네트워크 차단·자원 제한)
  research_api.py        Lean 연구실 API
  sketch_engine.py       스케치 후 채우기: 빈칸 → 자동화(경험 포함) → 채우기 모델 → 분해
  experience.py          경험 기억: 빈칸 풀이·막힌 곳·명제·계획 결과
  explore.py             특수한 경우 사다리와 아이디어 장부
  survey.py, literature.py  선행 연구 조사 (원문 대조)
  lean_repl.py           상주 Lean 작업자 (증명 상태에서 전술 실행)
  council_bench.py       모델 단독 vs Council 파이프라인 비교 (같은 비용 한도)
  training/              검증된 증명으로 로컬 수학 모델 LoRA 학습 (training/README.md)
frontend/src/
  App.jsx                수학 연구실 화면
  LegacyCouncil.jsx      자연어 풀이 화면
  MathText.jsx           Markdown + KaTeX 렌더링
```

테스트: `PYTHONPATH=backend backend/.venv/bin/python -m unittest discover -s backend/tests`

## 한계

- 자연어 모드의 "검증 통과"는 모델들의 판단입니다. 모든 모델이 같은 실수를 하면 통과할 수 있습니다. 확실해야 하는 결과는 Lean 연구실로 형식 검증하세요.
- Lean 검증은 *고정한 명제*에 대한 보증입니다. 원래 문제를 명제로 옮기는 과정은 사람이 확인해야 합니다(화면에서 "명제 확인 및 고정").
- 미해결 난제를 풀었다는 주장은 전문가 검토 전까지 믿지 마세요.
