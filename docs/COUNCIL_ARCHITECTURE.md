# Council 시스템 아키텍처와 실행 파이프라인

2026년 12월 14일 · 저장소 구현 기준

Council은 하나의 React 화면과 FastAPI 서버에서 두 가지 수학 풀이 방식을 제공한다. **수학 연구실**은 명제를 고정하고 증명 후보를 Lean으로 검사한다. **자연어 풀이**는 여러 모델이 독립적으로 풀이를 쓰고 서로 심사한다. 두 모드는 모델 호출과 저장 계층을 공유하지만, 작업을 실행하는 방식과 결과를 판정하는 기준이 다르다.

| 구분 | 수학 연구실 · 기본 화면 | 자연어 풀이 |
| --- | --- | --- |
| 작업 단위 | 여러 실행을 누적하는 연구 프로젝트 | 대화에 추가되는 질문과 답변 한 턴 |
| 실행 제어 | 서버 내부의 비동기 작업과 프로젝트별 실행 기록 | 일반 HTTP 응답 또는 요청에 연결된 스트림 |
| 진행 표시 | 브라우저가 프로젝트 상태를 주기적으로 조회 | 서버가 NDJSON 이벤트를 한 줄씩 전송 |
| 주요 산출물 | 명제, 보조정리 의존관계, 증명 후보, Lean 로그, 조건 목록 | 독립 풀이, 상호 심사표, 의장 답변, 최종 재심사 |
| 결과 해석 | 고정한 형식 명제와 그 가정 범위에서 검증 | 모델 심사 결과로 풀이의 신뢰도를 판단 |

## 1. 시스템 구성

~~~mermaid
flowchart TB
  subgraph Browser["브라우저 · React / Vite"]
    Lab["App.jsx · 수학 연구실"]
    Chat["LegacyCouncil.jsx · 자연어 풀이"]
  end
  subgraph Server["FastAPI · 단일 서버 프로세스"]
    API["main.py · 앱 수명 주기와 공통 API"]
    Research["research_api.py · 프로젝트 API"]
    Proof["proof_orchestrator.py · 계획과 증명 스케줄링"]
    Panel["orchestrator.py · 독립 풀이와 심사"]
    Context["문헌 조사 · 특수 사례 탐색 · 정리 검색"]
    Engine["스케치 / 전체 증명 작성과 수정"]
    Models["models.py · 모델 호출"]
    Storage["storage.py · 저장 및 버전 관리"]
  end
  Lab -->|HTTP 요청과 상태 조회| API
  Chat -->|HTTP 요청과 NDJSON 응답| API
  API --> Research --> Proof
  API --> Panel
  Proof --> Context
  Proof --> Engine
  Proof --> Models
  Engine --> Models
  Panel --> Models
  Models --> Providers["외부 모델 API / 선택적 Math Specialist"]
  Engine --> Local["선택적 로컬 증명 서버"]
  Context --> Papers["문헌 서비스와 Mathlib 색인"]
  Engine --> Lean["Docker · Lean 4 + Mathlib"]
  Proof --> Cert["선택적 계산 인증 컨테이너"]
  Proof --> Reading["proof_explainer.py · 검증된 증명 해설"]
  Reading --> Models
  Reading -->|중간 목표 조회| Lean
  Reading -->|설명과 보고서| Storage
  Proof --> Storage
  API --> Storage
  Storage --> DB[("SQLite · council.db")]
  Engine --> Memory["experience.py · 경험 검색과 기록"]
  Memory --> DB
~~~

개발 환경에서는 Vite가 기본적으로 `localhost:5173`에서 화면을 제공하고 `/api` 요청을 `127.0.0.1:8000`으로 전달한다. 연구실 화면은 `VITE_API_BASE`로 API 주소를 지정할 수도 있다. FastAPI가 작업을 조율하고, SQLite가 대화와 연구 상태를 보존하며, Docker 안의 Lean이 증명을 검사한다. 모델 제공사와 로컬 추론 서버는 각자 별도의 호출 대상이다.

### 주요 모듈과 책임

| 계층 | 구현 파일 | 책임 |
| --- | --- | --- |
| 화면 | [App.jsx](../frontend/src/App.jsx) · [LegacyCouncil.jsx](../frontend/src/LegacyCouncil.jsx) | 프로젝트 관리, 명제 확인, 실행 제어, 풀이와 심사 결과 표시 |
| API | [main.py](../backend/main.py) · [research_api.py](../backend/research_api.py) | 요청 검증, 작업 시작·중단, 상태 조회, 대화 스트리밍, 결과 내보내기 |
| 연구 실행 | [proof_orchestrator.py](../backend/proof_orchestrator.py) · [proof_types.py](../backend/proof_types.py) | 실행 설정, 계획 병합, 의존관계 판단, 병렬 탐색과 상태 갱신 |
| 조사·탐색 | [survey.py](../backend/survey.py) · [explore.py](../backend/explore.py) · [landscape.py](../backend/landscape.py) | 문헌 근거, 특수 사례, 수치 탐색 결과 수집 |
| 증명 생성 | [theorem_retrieval.py](../backend/theorem_retrieval.py) · [sketch_engine.py](../backend/sketch_engine.py) | 관련 정리와 과거 증명 검색, 증명 초안 작성과 빈칸 해결 |
| 검증 | [lean_runner.py](../backend/lean_runner.py) · [lean_repl.py](../backend/lean_repl.py) · [lean_sandbox.py](../backend/lean_sandbox.py) | Lean 소스 구성, 상주 작업자 관리, 격리 실행과 결과 판정 |
| 모델·비용 | [models.py](../backend/models.py) · [local_prover.py](../backend/local_prover.py) · [pricing.py](../backend/pricing.py) | 모델 선택과 호출, 로컬 증명 후보 생성, 사용량과 예상 비용 계산 |
| 데이터 | [storage.py](../backend/storage.py) · [experience.py](../backend/experience.py) | 프로젝트 문서와 대화 저장, 과거 경험 기록과 검색 |

## 2. 수학 연구실의 요청과 실행 수명 주기

연구실에서 **실행 한 번은 프로젝트 전체의 한 단계**일 수 있다. 자연어로 처음 문제를 만들면 계획을 세운 뒤 사용자가 명제를 확인할 때까지 기다린다. 명제를 고정한 다음 다시 실행하면 증명 탐색으로 넘어간다.

~~~mermaid
sequenceDiagram
  actor U as 사용자
  participant UI as 연구실 화면
  participant API as FastAPI
  participant Job as 프로젝트 작업
  participant DB as SQLite
  U->>UI: 문제와 가정 입력
  UI->>API: POST /api/research/projects
  API->>DB: 프로젝트 생성
  API-->>UI: 201 프로젝트
  UI->>API: POST /projects/{id}/run
  API->>DB: 실행 기록과 running 상태 저장
  API->>Job: 비동기 작업 등록
  API-->>UI: 202 실행 접수
  loop 실행 중
    Job->>DB: 단계별 결과와 이벤트 저장
    UI->>API: GET /projects/{id}
    API->>DB: 프로젝트 조회
    API-->>UI: 현재 상태와 시도 기록
  end
  Job->>DB: 계획 저장 및 awaiting_review 전환
  U->>UI: 목표와 보조정리 확인
  UI->>API: POST /projects/{id}/nodes/{node}/review
  API->>DB: 확인한 명제 고정
  UI->>API: POST /projects/{id}/run
  API->>Job: 증명 단계 시작
  Job->>DB: 검증 결과와 의존 가정 저장
  opt 목표 검증 후 자동 설명 조건 충족
    Job->>DB: 한국어 설명과 원문 대조 결과 저장
    Job->>DB: 목표 보고서 저장
  end
  opt 사용자가 저장된 설명 내려받기
    UI->>API: GET /projects/{id}/proof-report.md
    API-->>UI: Markdown 보고서
  end
~~~

그림의 `/projects`로 시작하는 경로에는 `/api/research`가 앞에 붙는다. 화면은 실행 중 첫 조회를 약 1초 뒤에 시작하고, 각 조회가 끝난 뒤 약 1.5초 후 다음 조회를 예약한다. 연구 작업은 서버의 `TASKS`에서 프로젝트 ID로 관리하므로 탭을 닫아도 실행이 이어질 수 있다. 명시적 중단은 `/stop`으로 요청한다.

### 프로젝트를 시작하는 두 가지 방법

- **자연어 문제만 입력**하면 `draft`로 시작한다. 목표 노드가 없으므로 일반 실행에서 `plan_phase`가 호출된다.
- **Lean 명제까지 입력**하면 목표 노드가 이미 있는 `awaiting_review`로 시작한다. 명제를 확인하고 고정하면 바로 증명 단계에 진입할 수 있다. 계획을 다시 세우는 `replan` 경로에서는 기존 목표를 유지하며, 설정에 따라 새 계획을 만들기 전에 직접 증명을 시도한다.

## 3. 계획 파이프라인

계획의 산출물은 **어떤 명제를 어떤 보조정리에 의존해 증명할지 표현한 그래프**다. 의존관계가 정해져야 동시에 풀 수 있는 문제와 기다려야 하는 문제가 구분된다.

1. **선행 연구 조사** — `survey_first`가 켜져 있고 문헌 기록이 없으면 관련 자료부터 조사한다. 출처와 검토 결과를 바탕으로 알려진 결과와 남은 문제를 정리한다. 자동 조사에 실패하면 이벤트를 남기고 본 작업을 계속할 수 있다.
2. **관점 전환** — 다른 수학 분야의 표현과 도구로 문제를 다시 기술한다. 이전 실행에서 저장한 관점이 있으면 재사용한다.
3. **대안 계획 작성** — 문헌 조사, 과거 계획의 성과, 사용자가 입력한 지침 등을 참고해 동일한 목표에 이르는 여러 경로를 만든다. API 기본값은 3개다.
4. **교차 비판과 수정** — 계획이 여러 개이고 교차 비판이 켜져 있으면 다른 모델이 논리적 공백을 찾고 작성자가 계획을 수정한다.
5. **병합과 점검** — 중복 보조정리를 합친다. 적용 가능한 명제에는 수치 반례 탐색을 수행하고, 독립적인 역번역과 반론 검토로 원문과 형식 명제의 차이를 찾는다.
6. **사용자 확인** — 사용자가 변수 범위, 가정, 결론, 인용 출처를 확인하고 명제를 고정한다. 고정 후에는 해당 명제를 수정할 수 없다. 가정이나 결론을 바꾸려면 별도 프로젝트를 만든다.

### 의존관계 예시

아래는 스케줄러를 설명하기 위한 가상 계획이다. A와 B를 모두 쓰는 경로와 C만 쓰는 경로가 같은 목표 G에 도달한다.

~~~text
보조정리 A ─┐
            ├─ 경로 1 · A와 B 모두 필요 ─┐
보조정리 B ─┘                             ├─ 목표 G 증명 시도
보조정리 C ─── 경로 2 · C만 필요 ─────────┘
~~~

A, B, C가 서로 독립이고 모두 고정됐다면 병렬로 탐색할 수 있다. C가 먼저 검증되면 A와 B가 끝나기 전에도 경로 2로 G에 도전할 수 있다. **경로가 준비됐다는 것은 G의 증명을 시작할 수 있다는 뜻**이다. G 자체의 증명도 Lean을 통과해야 한다.

## 4. 증명 파이프라인

### 4.1 실행할 노드 선택

`proof_phase`는 먼저 Lean 검증기를 사용할 수 있는지 확인한다. 이어서 명제 고정 여부와 선행 정리 충족 여부를 확인하고, 준비된 노드를 `parallel_nodes` 한도 안에서 실행한다. 보조정리가 검증되면 같은 실행 안에서 새로 준비된 노드를 추가한다. 스케줄러는 한 실행에서 각 노드를 최대 한 번 선택하며, 선택된 노드 내부에서는 여러 후보를 시도할 수 있다.

### 4.2 명제 하나를 푸는 순서

~~~mermaid
flowchart TD
  Start["준비된 노드"] --> Method{"계산 인증 대상인가?"}
  Method -->|예| Cert["독립 프로그램 실행과 검토"]
  Method -->|아니요| Retrieve["Mathlib 정리와 과거 증명 검색"]
  Retrieve --> Reuse["동일 명제의 미시도 증명이 있으면 재검증"]
  Reuse -->|통과| Done["노드 검증 완료"]
  Reuse -->|후보 없음 또는 실패 후 예산 남음| Direct["설정에 따라 로컬 모델과 작성 모델로 직접 시도"]
  Direct -->|통과| Done
  Direct -->|미해결| Review["반례와 논리적 공백 검토"]
  Review --> Choice{"증명 엔진"}
  Choice -->|sketch| Sketch["초안 작성과 빈칸별 탐색"]
  Choice -->|whole| Whole["전체 증명 생성과 오류 수정"]
  Sketch -->|상주 작업자 사용 불가| Whole
  Sketch --> Check["완성한 후보를 Lean으로 검사"]
  Whole --> Check
  Check -->|통과| Done
  Check -->|실패| Retry["진단을 기록하고 한도 내에서 재시도"]
~~~

동일 명제의 과거 증명을 재검증하는 시도도 예산을 사용한다. 검증기를 사용할 수 없거나 남은 시도가 없으면 탐색이 일찍 끝날 수 있다. 비판 모델 호출이 실패하면 해당 사실을 기록하고 비판 없이 진행할 수 있다.

### 4.3 두 증명 엔진

| 항목 | `sketch` · 기본 | `whole` |
| --- | --- | --- |
| 생성 단위 | 비형식적 수학 풀이와 빈칸이 있는 Lean 초안 | 완전한 Lean 증명 한 개 |
| 오류 처리 | 막힌 빈칸의 목표와 주변 가정을 이용해 부분 수정 | 이전 증명과 Lean 진단을 바탕으로 전체 수정 |
| 탐색 확대 | 어려운 빈칸을 작은 하위 목표로 분할 | 여러 독립 수정 경로를 병렬 실행 가능 |
| 실행 조건 | 빈칸 상태를 다룰 상주 Lean 작업자 필요 | 상주 작업자를 쓸 수 없을 때도 개별 검증으로 진행 가능 |

스케치 엔진은 빈칸마다 과거 성공 전술과 고정 자동화 전술을 먼저 실행한다. 해결되지 않으면 설정된 로컬 증명 모델, 빈칸 작성 모델, 목표 분할을 차례로 활용한다. 부분 성공은 다음 탐색에 유용하지만 최종 판정은 완성된 증명 전체를 검사한 뒤에 내린다.

## 5. 판정 기준과 보증 범위

### Lean 검증

1. 생성된 코드가 허용된 조각과 전술 규칙을 지키는지 확인한다. 미완성 증명이나 새 공리 도입을 허용하지 않는다.
2. 고정된 목표와 필요한 선행 정리를 조합해 검사할 Lean 소스를 만든다. 인용 결과와 계산 인증 결과를 사용했다면 명시적인 가설로 포함한다.
3. 상주 작업자를 사용할 수 있으면 사전 검사한다. 여기서 실패한 후보는 진단을 반환한다. 상주 작업자가 없으면 개별 검사 경로로 진행한다.
4. 최종 성공 판정에는 새 Lean 프로세스의 확인 검사가 필요하다. 허용 공리는 `propext`, `Classical.choice`, `Quot.sound`다. 실행은 자원과 네트워크가 제한된 Docker 환경에서 이뤄진다.

### 계산 인증과 조건부 검증

[cert_track.py](../backend/cert_track.py)는 유계 범위의 부등식처럼 구간 연산으로 검사할 수 있는 보조정리를 처리한다. 서로 다른 계열의 두 모델이 독립적으로 프로그램을 작성하고 각각 격리 환경에서 실행한다. 별도 검토자가 두 구현이 원래 주장을 충실하게 검사하는지 확인한다. 두 실행과 검토가 모두 성공하면 보조정리에 `certified`가 기록된다.

| 표시 또는 근거 | 해석 |
| --- | --- |
| 프로젝트 `verified` | 고정한 목표가 Lean을 통과했고, 사용한 경로에 별도로 기록된 인용·계산 인증 조건이 없다. 명제 본문에 명시한 가정은 여전히 적용된다. |
| 프로젝트 `conditionally_verified` | 인용 결과 또는 계산 인증 결과를 가정하면 목표가 Lean을 통과한다. 목표의 `conditional_on`에서 조건을 확인한다. |
| 보조정리 `certified` | 독립 계산과 검토를 통과했다. 이를 사용하는 Lean 증명에서는 가설로 취급한다. |
| 수치 반례 후보·비판·문헌 요약 | 명제나 전략을 다시 검토할 근거다. 그 자체로 증명 완료를 판정하지 않는다. |

Lean이 검사한 명제가 사용자의 원래 수학 문제와 일치하는지는 명제 확인 단계에서 판단해야 한다. 예를 들어 원문에 있는 ‘모든 실수’가 형식화 과정에서 ‘모든 양의 실수’로 좁아졌다면 해당 증명은 양수 범위만 보장한다.

### 검증 후 사람이 읽는 증명

일반 연구나 수동 검증이 끝나면 [proof_explainer.py](../backend/proof_explainer.py)가 검증된 목표와 보조정리를 한국어로 설명할 수 있다. 상주 Lean 작업자에서 가져온 중간 목표와 각 설명이 인용한 실제 증명 행을 함께 표시한다. 코드가 인용 일치와 누락을 검사하고 모델이 번역과 논리 전개를 검토한다.

**연구실의 ‘자연어 증명’ 탭**은 이미 검증한 증명을 읽고 대조하는 화면이다. 7절의 자연어 풀이 모드는 질문에서 출발해 새 풀이를 작성한다. 해설이 누락되거나 검토에 실패해도 Lean의 판정은 유지된다. 자동 생성 조건, 재작성과 보고서 상태는 [파이프라인 7절](COUNCIL_PIPELINE.md#reading)에 정리했다.

## 6. 탐색과 학습은 어디에 연결되는가?

| 기능 | 입력과 처리 | 본 증명과의 관계 |
| --- | --- | --- |
| 특수 사례 탐색 `explore` | 쉬운 경우를 제안하고 증명한 뒤 공통 기법, 장애물, 추측을 추출하고 교차 검토한다. | 아이디어 장부와 다음 탐색에 사용한다. 특수 사례의 성공만으로 일반 목표를 검증하지 않는다. |
| 수치 지형 분석 `landscape` | 등록된 문제별 CPU 도구로 부등식의 여유가 작아지는 구간 등을 찾는다. | 계획과 사례 선택을 돕는 관찰 자료다. |
| 정리 검색 | Mathlib과 이전 프로젝트에서 관련 정리와 과거 증명을 찾는다. | 동일 명제의 과거 증명도 현재 환경에서 다시 검사한다. |
| 경험 기반 학습 | SQLite에 성공 전술, 실패 진단, 명제별 탐색 결과, 계획 성과를 기록한다. | 다음 실행에서 전술 후보를 먼저 시도하거나 모델 입력에 사례를 추가한다. |
| 가중치 기반 학습 | 검증된 예제로 별도 LoRA 학습과 평가를 진행하고 선택한 어댑터를 서버에 연결한다. | 증명 후보를 생성하는 모델에 영향을 준다. 일반 연구 실행이 자동으로 가중치를 갱신하지는 않는다. |

경험 검색과 모델 학습의 세부 절차, 실험 수치는 [Council 학습 전략](COUNCIL_LEARNING.md)에 정리했다.

## 7. 자연어 풀이 파이프라인

[orchestrator.py](../backend/orchestrator.py)는 자연어 풀이를 조율한다. 사용 가능한 모델에 서로 다른 출발 전략을 주고, 작성과 심사를 분리한다.

~~~text
질문과 대화 이력
  → 여러 모델이 독립적으로 풀이 작성
  → 작성자를 가린 채 다른 모델이 후보별 심사
  → 통과 후보가 없으면 설정 횟수 안에서 수정과 재심사
  → 의장이 후보를 선택해 정리하거나 미해결 지점 명시
  → 별도 모델이 최종 답변 심사, 필요하면 수정 후 다시 검사
  → 대화 저장과 결과 반환
~~~

심사자는 `correct`, `minor_gap`, `incomplete`, `wrong` 판정과 첫 오류를 기록한다. `candidate_passed_panel`은 후보 단계의 통과 여부이고 `verified_by_panel`은 최종 답변에 대한 심사 결과다. 의장이 다시 쓴 문장에서 오류가 생길 수 있어 두 결과를 구분한다. 두 필드 모두 모델 심사에 관한 값이다.

일반 요청은 `POST /api/council`, 진행 상황을 받는 요청은 `POST /api/council/stream`이다. 스트림은 `progress` 이벤트를 보내고 `result` 또는 `error`로 끝난다. 연결이 끊기면 서버는 해당 스트림에서 진행 중인 작업을 취소한다.

## 8. 데이터 저장과 장애 복구

SQLite의 기본 파일은 `backend/council.db`다. 연구 프로젝트는 버전이 있는 JSON 문서로 저장한다. 노드와 시도 이력은 프로젝트 문서에 포함된다.

~~~text
research_projects
└─ 프로젝트 문서
   ├─ problem / assumptions       원문과 가정
   ├─ plan / nodes               계획, 목표, 보조정리, 의존관계
   │  ├─ attempts                증명 후보, 검사 소스와 진단
   │  └─ explanation             노드별 설명, 인용과 검토 결과
   ├─ proof_report               목표 보고서의 순서, 가설, 검증 정보와 설명 상태
   ├─ reviews / sources          검토 결과와 출처
   ├─ runs                       실행별 설정과 종료 상태
   └─ events                     진행 중 발생한 주요 사건

experience                       프로젝트를 넘어 검색하는 경험
conversations / turns            자연어 대화와 턴별 결과
~~~

### 상태를 읽는 법

| 확인 위치 | 주요 상태 | 뜻 |
| --- | --- | --- |
| 프로젝트 | `draft` · `awaiting_review` · `ready` | 계획 전, 명제 확인 대기, 탐색 준비 |
| 프로젝트 | `running` · `blocked` · `interrupted` | 실행 중, 진행이 막힘, 실행 중단 |
| 프로젝트 | `verified` · `conditionally_verified` | 목표 검증 완료, 또는 외부 가정에 의존해 검증 완료 |
| 개별 실행 | `completed` · `budget` · `timeout` · `failed` · `interrupted` | 해당 실행이 끝난 이유 |

예를 들어 `runs[-1].status = completed`와 프로젝트의 `status = awaiting_review`는 동시에 성립한다. 계획 작성이 정상적으로 끝났고 사용자의 명제 검토를 기다리는 상황이다.

- **동시 수정** — 저장할 때 이전 버전을 비교해 오래된 화면의 변경이 더 최근 작업을 덮어쓰는 일을 방지한다. 실행 중인 프로젝트의 중복 실행도 제한한다.
- **서버 재시작** — DB별 서버 잠금을 획득한 뒤 이전에 실행 중이던 작업을 `interrupted`로 정리한다. 저장된 진행 상황은 유지되며 계속하려면 새 실행을 시작한다.
- **실행 한도** — `RunRequest`의 API 기본값은 300초, 계획 3개, 동시 노드 3개, 탐색 경로 1개, `max_attempts=3`이다. 시도 수는 엔진별 탐색에 적용되므로 전체 모델 호출 수와 다르다. `max_cost_usd`는 기본 미설정이며, 설정하면 추정 비용을 기준으로 실행을 제어한다.

## 9. 자주 쓰는 API와 결과 확인 순서

연구실 경로는 `/api/research` 기준이다. 아래에서 `P`는 `/projects/{project_id}`, `N`은 `P/nodes/{node_id}`를 줄인 표기다.

| 메서드 | 경로 | 역할 |
| --- | --- | --- |
| GET | `/verifier` · `/experience` | Lean 가용 상태와 종류별 경험 수 조회 |
| POST / GET | `/projects` | 프로젝트 생성 / 목록 조회 |
| GET | `P` | 실행, 노드, 시도, 이벤트 조회 |
| POST | `P/run` · `P/stop` | 현재 단계 시작 또는 작업 취소 |
| POST | `N/review` · `N/verify` | 명제 수정·고정 또는 직접 제출한 증명 검증 |
| POST | `P/survey` · `P/explore` · `P/landscape` | 문헌 조사, 특수 사례 탐색, 수치 분석 |
| PUT / POST | `P/guidance` / `P/replan` | 연구 지침 갱신 / 같은 목표의 계획 재구성 |
| POST | `P/explain` | 검증된 목표 또는 선택한 보조정리의 설명 생성 |
| GET | `P/proof-report.md` | 저장된 증명 설명을 Markdown으로 내려받기 |
| GET | `P/export` | 실패 이력을 포함한 프로젝트 JSON 반환 |
| GET | `N/source` | 소스가 있는 가장 최근 시도의 Lean 파일 반환 |

결과를 검토할 때는 **프로젝트 상태 → 목표 명제와 의존 가정 → 해당 시도의 검증 로그 → 내보낸 소스** 순서로 확인한다. `N/source`는 소스가 있는 최신 시도를 반환하므로 실패한 후보의 파일일 수도 있다. 검사 결과와 함께 읽어야 한다.

## 관련 문서

- [README.md](../README.md) — 로컬 실행, 모델 연결, Lean 환경 준비
- [COUNCIL_PIPELINE.md](COUNCIL_PIPELINE.md) — 연구실의 개별 탐색 단계와 전술
- [COUNCIL_LEARNING.md](COUNCIL_LEARNING.md) — 경험 기억, LoRA 학습, 실험 결과
- [backend/training/README.md](../backend/training/README.md) — 학습 데이터 준비, 모델 연결, 평가 절차

이 문서는 저장소의 코드와 기존 문서를 대조한 구조 설명이다. 그림은 Mermaid를 지원하는 Markdown 뷰어에서 렌더링되며, 상대 링크는 저장소의 `docs/` 위치를 기준으로 한다.
