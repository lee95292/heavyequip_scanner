# 국내 매물 가격 모델 재학습

입력은 제조사를 포함해 선택한 **모델명, 연식, 사용시간(선택)**이다. 국내 그린중기 매물만 사용하고, 예측 대상은 실제 거래가가 아닌 매물 호가다. 사용시간 누락은 0으로 바꾸지 않는다. 해외 데이터는 학습·검증·평가에서 모두 제외한다.

## 원본 보존과 검증

- `snapshot_retraining`은 MySQL의 읽기 전용 일관된 스냅샷에서 원본 세 테이블을 가져온다. 원본 DB에 UPDATE/DELETE를 하지 않는다.
- 출력 디렉터리는 새 경로여야 한다. 원본 압축 파일마다 행 수와 SHA-256을 기록한다. 원본 모델명과 기존 `model_norm`은 파생 데이터에도 남긴다.
- 모델명의 소수점과 세부 형식(LGP, LC 등)을 유지한다. 제조사·원문 모델명이 일치하는 규칙 승인과 AI 검토 승인을 구분한다. 서로 다른 모델, 잘린 세부 형식, 추정이 필요한 이름은 미확정으로 남긴다.
- AI는 제조사·분류·모델명 근거만 검토한다. 가격, 연락처 열, 전체 설명은 요청에 포함하지 않는다. 설명은 서버 안에서 명시적인 사용시간만 추출할 때 사용한다.
- AI 요청은 중복 근거를 묶은 후 최대 100개씩, 동시 요청 1개, 요청 시작 간격 최소 60초로 실행한다. 응답과 결정은 권한 제한 파일에 저장하고 재실행 시 재사용한다. 오류를 자동 반복 요청하지 않는다.
- 게이트웨이 접두부를 제거한 뒤 JSON의 모든 식별자를 검증한다. 모델명이 원문에 실제로 있는지, 접미사나 상충하는 모델을 누락하지 않았는지 다시 검사한다. AI 응답만으로 원문에 없는 모델을 만들지 않는다.
- `DX3207` 같은 세대 번호 결합 의심 표기는 자동 교정하지 않는다. 시간 단위 `만`을 처리하고, 킬로미터·서로 다른 사용시간·범위 표현은 정확한 시간으로 간주하지 않는다.
- 최종 결과는 별도 `normalized-v2/rows.jsonl.gz`에 기록하며 원본 스냅샷 해시를 다시 확인한다. 미확정 기록은 삭제하지 않고 학습에서 제외한다.

## 실행

저장 공간과 DB 읽기 권한이 있는 서버에서 저장소 루트를 작업 디렉터리로 사용한다. API 키는 저장소 밖의 권한 600 파일 또는 비공개 실행 디렉터리에서 읽는다. 키 값을 명령행이나 로그에 적지 않는다.

```bash
prediction/.venv/bin/python -m prediction.snapshot_retraining work/retraining-YYYYMMDD
prediction/.venv/bin/python -m prediction.prepare_retraining work/retraining-YYYYMMDD dashboard/data/specifications/20261018-cat-legacy-v7/index.json
prediction/.venv/bin/python -m prediction.domestic_review work/retraining-YYYYMMDD
prediction/.venv/bin/python -m prediction.ai_normalization_review work/retraining-YYYYMMDD --key-file /private/path/aiapi.key --model gpt-5.6-sol --max-new-batches 1
```

첫 묶음의 원문 대조를 확인한 뒤 `--max-new-batches` 없이 같은 명령을 실행하면 이어서 처리한다. `--max-new-batches 0`은 이미 저장된 응답만 재처리한다. 기본 주소는 `https://aiapi.mglee.dev/v1`이다. 같은 서버에서 실제 백엔드임을 확인한 경우에만 `--base-url http://127.0.0.1:1455/v1`을 사용한다.

```bash
prediction/.venv/bin/python -m prediction.finalize_retraining work/retraining-YYYYMMDD
prediction/.venv/bin/python -m prediction.train_unified work/retraining-YYYYMMDD/normalized-v2/rows.jsonl.gz work/retraining-YYYYMMDD/unified-candidate
prediction/.venv/bin/python -m prediction.evaluate_unified work/retraining-YYYYMMDD/unified-candidate prediction/artifacts work/retraining-YYYYMMDD/evaluation
```

## 학습과 평가

원문 근거를 검증한 국내 데이터 중 가격·연식이 유효한 기록을 사용한다. 같은 판매자·모델·연식은 반복 매물 가능성이 있어 가장 최근 기록 하나로 묶는다. 이 기준은 서로 다른 장비까지 합칠 수 있으므로 제거 수와 한계를 보고서에 남긴다. 사용시간 변경으로 동일 매물이 다른 평가 구간에 들어가지 않도록 묶음 키에서 사용시간은 제외한다.

날짜 순서로 학습·검증·최종 평가를 나눈다. 세 가지 LightGBM 설정을 검증 MAE로 선택하고 **선택한 하나만** 저장한다. 최종 평가 데이터는 설정 선택에 사용하지 않는다. 모델별 평가, 사용시간 없는 입력 평가, 학습에 없던 모델 수, 모델별 중앙값 기준선도 기록한다.

기존 운영 모델과는 같은 최종 평가 매물 중 제조사와 모델이 일치하는 지원 범위에서 비교한다. 비교 범위 밖의 모델이 좋아졌다고 추론하지 않는다. API는 학습된 모델 목록의 식별자로 모델을 선택하고, 알 수 없는 모델을 다른 장비로 대체하지 않는다.

가격 범위는 검증 데이터 절대오차의 90% 분위수를 이용한 참고 범위다. 시간 순 분할에 따른 분포 변화가 있으므로 개별 모델의 보장된 신뢰구간으로 표시하지 않는다. 사용시간 표본이 적으면 시간 입력의 효과도 제한적이다.

## 산출물과 운영 반영

- `prepared-v1/diagnosis.json`: 원본 진단, 출처별 결측 수, 가격·연식 유효 수.
- `domestic-v1/`: 국내 원문별 규칙 결정과 AI 검토 대기 목록.
- `ai-review/`: 요청 간격 상태, 비공개 응답 캐시, 원문 대조 결정, 진행 수.
- `normalized-v2/report.json`: 최종 승인·미확정·제외 수, 사용시간 보정 수, 원본 해시 재검증.
- `unified-candidate/manifest.json`: 분할·오차·표본 수·버전·파일 해시·제약 사항.
- `unified-candidate/members.json`: 학습/검증/평가의 원본 ID와 반복 매물 묶음.
- `evaluation/evaluation.json`: 동일 평가 매물 비교와 실제 런타임 입력 검증.

학습 스크립트는 운영 `latest.json`이나 PM2 서비스를 변경하지 않는다. 운영 반영 전에 기존 포인터·서비스·화면 빌드를 보존하고, 새 코드에서 기존 모델과 새 후보를 모두 읽을 수 있는지 검사한다. 그다음 검증된 번들을 설치하고 포인터를 원자적으로 변경한다. 문제 발생 시 이전 포인터와 코드를 복구한다. 원본 데이터와 API 키는 Git에 넣지 않는다.
