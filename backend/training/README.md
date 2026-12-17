# Council 로컬 수학 모델 학습

현재 구현은 **학습 데이터 준비 → LoRA 지도 미세조정(SFT) → 학습 모델 연결 → Lean 평가**를 위한 도구입니다.
첫 실제 학습 결과는 `training-runs/math-specialist-001/RESULTS.md`에 기록했습니다.
학습 완료와 성능 향상은 구분하며, 확대 실험의 결과도 각 실행 폴더에 별도로 기록합니다.
클라우드 GPU를 임대하지 않습니다. Mac용 학습 패키지는 별도 환경에 설치하며, 베이스 모델은 실제 학습 실행 때 다운로드합니다.

## 무엇을 학습하는가

초기 목표는 Lean 증명 코드 생성과 검증 오류 수정입니다. 일반 수학 추론 능력이나
새 난제 해결 능력이 자동으로 향상된다는 뜻은 아닙니다.

- 입력: 고정된 명제, 문제·가정, 검증된 선행 보조정리, 필요하면 이전 실패 코드와 진단
- 출력: 실제 Lean을 통과한 증명 JSON
- 모델의 설명문은 커널에서 검사하지 않았으므로 정답 학습 대상으로 사용하지 않습니다.
- 실패 코드는 정답으로 학습하지 않습니다. 성공한 수정 증명의 입력 문맥으로만 씁니다.
- mock, 미확인 명제, 미검증 증명, 검증기 장애·시간초과를 성공 데이터로 사용하지 않습니다.

## 1. 데이터를 모으고 다시 검사하기

먼저 Council에서 실제 Lean 검증을 통과한 다양한 프로젝트를 축적하세요.
학습/평가로 나눌 만큼 독립적인 문제군이 필요합니다. 현재 20개 예제는 검증기 점검용이며,
그것만 학습해 일반화 능력을 평가하면 안 됩니다.

저장소 루트에서:

```sh
PYTHONPATH=backend backend/.venv/bin/python backend/training/export_data.py \
  --output training-data/run-001
```

이 명령은 DB에 저장된 성공 상태만 믿지 않고, 고정 명제와 의존 보조정리를 Lean으로
재검증합니다. 기존 평가용 20개 정리가 들어 있는 문제군은 제외합니다. 별도의 평가
문제도 `--reserve path/to/problems.json`에 `[{"statement": "..."}]` 형식으로 지정할 수 있습니다.

출력:
- `train.jsonl`: 증명 생성 및 오류 수정 학습 예제
- `validation.jsonl`: 문제군 단위로 분리한 개발용 검증 예제
- `manifest.json`: 분할, 제외 이유, 원본 프로젝트/명제 ID, Lean 소스 해시와 도구 정보

같은 프로젝트의 모든 보조정리와 수정 이력은 같은 분할에 둡니다. 서로 다른 프로젝트라도
동일한 명제가 있으면 같은 문제군으로 합칩니다. 공백을 제외한 동일 문장을 기준으로 하므로
변수명만 바꾼 명제나 동치인 문제의 누수는 별도 검토가 필요합니다. 데이터셋 스냅샷을 만든 뒤
분할을 고정해서 사용하세요. 새 데이터셋에서는 연결 관계가 바뀌어 분할도 바뀔 수 있습니다.

데이터에는 원래 문제와 증명 코드가 포함됩니다. 외부 데이터나 제공사 모델 출력을 추가한다면
학습에 사용할 수 있는 라이선스·조건과 출처를 함께 확인하세요. 내보내기는 로컬에서만 수행합니다.

## 1.1 검증된 확대 커리큘럼

`build_expanded.py`는 프로젝트가 작성한 51개 학습 유형에서 정리 500개를 만들고,
증명 생성 500개 + 오류 수정 500개로 총 1,000개 학습 예제를 구성합니다.
개발 검증은 다른 6개 유형의 정리 24개(48개 예제), 최종 평가는 또 다른 6개 유형의
정리 24개입니다. 기존 회귀 벤치마크의 동일 명제는 제외합니다.

```sh
# Colima를 사용하는 현재 Mac; 다른 Docker 환경은 해당 소켓을 사용하세요.
DOCKER_HOST=unix://$HOME/.colima/default/docker.sock PYTHONPATH=backend:backend/training \
  backend/.venv/bin/python backend/training/build_expanded.py --output training-data/expanded-new
```

실제 Lean 검증과 공리 검사를 통과한 정답만 채택합니다. 오류 입력도 실제 컴파일 실패를
확인합니다. 여러 명제를 묶어 검사해 Mathlib 로딩 비용을 줄이며, 배치가 실패하면
오류가 없는 다른 정리도 개별 재검증 없이 성공으로 처리하지 않습니다.
`verification-cache.jsonl`은 중단 후 재실행할 때 재사용합니다. 완료된 manifest는 덮어쓰지 않습니다.

이 데이터는 템플릿을 변형한 **초등 수준 합성 커리큘럼**입니다. 500개의 독립적인 증명 전략이나
자연 발생한 모델 오류 500개가 아닙니다. 현재 오류는 의도적으로 손상한 증명에서 실제 얻은
Lean 진단입니다. 유형 단위 분리는 모든 수학적 동치나 전략 중복의 부재를 보장하지 않습니다.
외부에서 얻은 정리나 자연 발생 오류를 추가할 때도 별도의 출처와 검증 기록이 필요합니다.

## 2. Mac GPU 환경 (기본 경로)

M2 / 16GB Mac에서는 MLX의 Metal GPU를 사용합니다. 현재 프로젝트의 `.venv-mlx`에
별도 설치했으며, 웹앱의 Python 환경과 분리했습니다. 설치 버전은
`requirements-mlx.lock.txt`에 고정했습니다. 다른 Apple Silicon Mac에서 다시 설치하려면:

```sh
python3.13 -m venv .venv-mlx
.venv-mlx/bin/python -m pip install -r backend/training/requirements-mlx.lock.txt
.venv-mlx/bin/python backend/training/train_mlx.py --doctor
```

GPU 접근이 제한된 샌드박스에서는 Metal device 오류가 날 수 있습니다. 일반 Mac 터미널에서
실행하거나 해당 실행 환경의 GPU 접근 권한을 사용해야 합니다. CPU로 조용히 대체하지 않습니다.

다운로드 없이 GPU 학습 경로를 점검하려면:

```sh
.venv-mlx/bin/python backend/training/train_mlx.py \
  --smoke-test --output training-runs/mlx-smoke.json
```

이 검사는 **작은 무작위 Qwen 구조 모델과 합성 토큰**으로 4비트 양자화, LoRA,
실제 GPU 역전파, 어댑터 저장·다시 읽기를 검사합니다. 수학 학습이나 품질 개선 실적이 아닙니다.

## 3. M2에서 추가 학습

기본 설정은 첫 실험용 `mlx-community/Qwen2.5-1.5B-Instruct-4bit`입니다.
최신 최고 성능 모델이라는 의미는 아닙니다. 해당 모델은 첫 실제 학습 실행에서 다운로드하며,
모델 캐시는 기본적으로 프로젝트의 `.cache/huggingface`에 저장합니다.

| 설정 | 기본값 | 목적 |
|---|---|---|
| 베이스 가중치 | MLX 4비트 | 통합 메모리 사용 절감 |
| 학습 방식 | QLoRA, 마지막 16개 층, rank 8 | 베이스를 고정하고 어댑터 학습 |
| 배치 / 누적 | 1 / 4 | 메모리를 줄이고 4개 micro-step마다 업데이트 |
| 문맥 길이 | 2048 tokens | 초기 메모리·처리 시간 절충 |
| 체크포인팅 | 사용 | 중간 결과 재계산으로 메모리 절약 |
| GPU 할당 한도 | 8GiB | macOS와 다른 앱에 공간 확보 |
| 실행량 | 100 micro-steps | 초기 제한된 실험 |

먼저 데이터만 검사합니다. 이 단계에는 MLX 설치나 모델 다운로드가 필요 없습니다.

```sh
backend/.venv/bin/python backend/training/train_mlx.py \
  --data training-data/run-001 --output training-runs/mac-001 --check-only
```

실제 학습은 검증 증명이 충분히 모인 다음 실행합니다:

```sh
.venv-mlx/bin/python backend/training/train_mlx.py \
  --data training-data/run-001 --output training-runs/mac-001
```

모델을 고정하려면 `--revision`에 Hub commit SHA를 지정하세요. 선택된 snapshot 경로와
revision, 데이터셋 해시, 라이브러리 버전은 `training_manifest.json`에 저장됩니다.
이미 존재하는 출력 폴더는 덮어쓰지 않습니다.

`metrics.jsonl`에서 검증 loss, 학습 loss, tokens/sec, peak memory를 확인합니다.
여유가 있으면 동일한 데이터와 길이에서 `--batch-size 2 --accumulation 2`를 비교하고,
더 빠르면서 메모리 한도를 넘지 않는 설정을 채택하세요. 배치 4도 지정할 수 있습니다.
배치 증가가 항상 더 빠른 것은 아니며 GPU 100% 점유를 보장하지 않습니다.

길이를 초과한 증명을 자동으로 자르지 않습니다. 필요하면 `--max-length 4096`으로
늘리되 메모리 사용을 다시 확인하세요. 이 Mac에서 `--memory-gib`는 최대 10GiB까지
허용하며 시스템 권장 한도도 함께 적용합니다. MLX 할당 한도는 전체 시스템의 메모리
사용량이나 swap을 제어하는 값이 아닙니다. OS의 GPU 메모리 설정(sysctl)은 바꾸지 않습니다.
학습 중에는 큰 로컬 추론 모델이나 Docker 작업을 동시에 돌리지 않는 것이 좋습니다.

완료 결과는 `adapter/adapters.safetensors`와 `adapter/adapter_config.json`입니다.
기본값으로 50 micro-step마다 어댑터를 저장합니다. 이는 optimizer 상태까지 보존하는
정확한 학습 재개 체크포인트는 아닙니다. 현재 래퍼에는 중단 후 자동 재개 기능이 없습니다.

확대 데이터에 대한 예시 설정:

```sh
.venv-mlx/bin/python backend/training/train_mlx.py \
  --data training-data/expanded-new --output training-runs/expanded-new \
  --steps 500 --batch-size 2 --accumulation 4 --learning-rate 0.00005 \
  --max-length 1024 --no-grad-checkpoint --eval-every 100 --patience 2 --min-delta 0.01
```

`--patience 2`는 검증 loss가 두 번 연속 충분히 개선되지 않으면 종료합니다.
`--min-delta`는 조기 종료의 개선 기준이며, 체크포인트는 작은 차이라도 가장 낮은 검증 loss를
기록한 것을 저장합니다. 종료 후 `best_adapters.safetensors`를 `adapters.safetensors`로 복원하며,
선택된 iteration과 loss는 manifest에 남깁니다. 기본 `--patience 0`은 이 기능을 끕니다.
MLX의 검증 callback은 해당 iteration의 업데이트 전 실행되므로 기록된 iteration은
그때까지 처리한 micro-step 수입니다. 누적 중인 gradient는 어댑터에 포함되지 않습니다.
`--no-grad-checkpoint`는 재계산을 줄이지만 메모리 사용량이 늘어납니다.

기존 `train_lora.py`와 `requirements.txt`는 CUDA 서버/Kaggle용 대안으로 유지합니다.
Mac의 `.venv-mlx`에는 CUDA용 Torch/TRL 패키지를 설치하지 마세요.

## 4. 학습한 모델을 이 Mac에서 Council에 연결

완료된 실행 폴더를 지정하면 기록된 베이스 snapshot과 해당 어댑터로 로컬 서버를 엽니다.

```sh
.venv-mlx/bin/python backend/training/serve_mlx.py --run training-runs/mac-001
```

`backend/.env`를 설정한 뒤 Council 백엔드를 재시작합니다:

```dotenv
MATH_MODEL_BASE_URL=http://127.0.0.1:8080/v1
MATH_MODEL_NAME=default_model
```

MLX 서버의 `default_model` 별칭은 서버 시작 시 지정한 베이스+어댑터를 사용합니다.
임의의 모델 이름을 보내면 다른 모델을 로드할 수 있으므로 이 별칭을 사용하세요.
`Math Specialist`를 증명 모델로 선택할 수 있습니다. 서버는 localhost에만 바인딩합니다.
베이스 snapshot 캐시를 지우면 서버를 시작할 수 없으므로 학습 결과와 함께 보존하세요.
GPU smoke test 결과는 실제 학습 결과로 연결할 수 없습니다.

## 5. 좋아졌는지 평가하기

같은 서버 주소·모델 이름에서 베이스 모델과 어댑터 모델을 각각 제공하거나 환경설정을
바꾸어, 같은 Lean 이미지·문제·호출 수·시간 예산으로 비교하세요.

```sh
.venv-mlx/bin/python -m mlx_lm server --model <베이스 모델 경로> [--adapter-path <어댑터>] --port 8081 &
backend/.venv/bin/python backend/training/prover_eval.py --url http://127.0.0.1:8081/v1 \
  --k 4 --output training-runs/prover-eval/baseline.json
# 어댑터를 붙여 같은 조건으로 재실행 후 두 결과 비교
```

기존 20개는 회귀/동작 점검용입니다. 실질적인 채택 판단에는 학습에서 완전히 분리한
더 크고 다양한 외부 평가 문제군이 필요합니다. `prover_eval.py`의 기본 문제는 `benchmarks/council_v1.json`입니다.

핵심 지표: 첫 시도 증명 성공률, 동일한 시도 예산의 성공률, 검증된 증명당 시간·토큰,
기존 문제에서의 성능 저하. 학습 loss가 낮아져도 증명 성공률이 좋아졌다는 뜻은 아닙니다.
검증셋을 반복해서 보며 선택한 모델의 최종 성능은 별도 미사용 테스트셋에서 평가하세요.

### 커리큘럼의 독립 평가 실행

```sh
DOCKER_HOST=unix://$HOME/.colima/default/docker.sock \
  .venv-mlx/bin/python backend/training/evaluate_specialist.py \
  --run training-runs/expanded-new --data training-data/expanded-new \
  --comparison-run training-runs/math-specialist-001 \
  --max-tokens 256 --output training-runs/expanded-new/heldout-evaluation.json
```

기본 모델, 이전 어댑터(선택), 새 어댑터를 동일한 heldout 정리에 한 번씩 적용합니다.
온도 0, 동일 출력 길이 제한을 쓰며 정답 증명은 입력에 넣지 않습니다.
JSON 파싱 실패도 실패로 집계하고, 증명은 실제 Lean으로 검사합니다.
검증기 장애는 오답으로 집계하지 않고 실행을 중단합니다. 평가 문제를 본 뒤 학습을
조정했다면 다음 최종 평가에는 새 미사용 문제군을 사용해야 합니다.

## 이후 단계

검증된 데이터와 안정적인 베이스라인이 확보되면 Lean의 실제 검증 결과를 보상으로 하는
강화학습(RLVR/GRPO)을 검토할 수 있습니다. 여기에는 반복 생성·검증 비용과 보상 우회 방지,
독립 검증 강화가 필요합니다. 현재 GRPO 학습이나 온라인 자동 재학습은 구현하지 않았습니다.

참고: [TRL SFT](https://huggingface.co/docs/trl/sft_trainer),
[PEFT LoRA](https://huggingface.co/docs/peft/quicktour),
[TRL GRPO](https://huggingface.co/docs/trl/grpo_trainer).

Mac 참고: [MLX-LM LoRA](https://github.com/ml-explore/mlx-lm/blob/main/mlx_lm/LORA.md), [기본 모델](https://huggingface.co/mlx-community/Qwen2.5-1.5B-Instruct-4bit).
