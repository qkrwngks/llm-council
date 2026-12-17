# 벤치마크 문제 세트

- `council_v1.json`: 모델 단독 vs Council 파이프라인 비교용 24문제(쉬움·보통·어려움·최전선).
  실행 방법은 저장소 README의 "효과 측정" 절과 `backend/council_bench.py --help`를 보세요.
- `small_theorems.json`(20개), `inequalities.json`(16개): 참고 증명이 붙은 검증기 점검용 세트.
  연구 수준 추론의 근거가 아니며, 참고 증명은 실제 Lean 통과 여부를 매번 확인합니다.

```sh
cd backend
.venv/bin/python council_bench.py --fixtures --problems benchmarks/small_theorems.json   # API 없음
.venv/bin/python council_bench.py --check --tiers easy,medium,hard,frontier              # API 없음
```

`results/`에는 실제 실행 기록(JSON)과 그 실행의 프로젝트·경험 DB가 저장됩니다.
