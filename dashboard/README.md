# Dashboard

`crawl/config.json`의 MySQL 접속정보를 사용해 `heavyequip_scanner.listings` 레코드를 보여주는 Node + React 대시보드입니다.

## 실행

```bash
cd dashboard
npm install
npm run dev
```

- React: `http://localhost:5173`
- API: `http://localhost:5050/api/listings`

빌드된 파일을 Node 서버 하나로 띄우려면 아래처럼 실행합니다.

```bash
npm run build
npm start
```

- Dashboard: `http://localhost:5050`

## PM2 일일 크롤링

`ecosystem.config.cjs`는 대시보드, 가격 예측 API, 일일 크롤링 워커를 함께 실행합니다.

```bash
pm2 start ecosystem.config.cjs
pm2 startup
pm2 save
```

일일 워커는 기본적으로 매일 KST `02:00`에 최근 1일 목록을 추가하고, 이전 실행에서 남은
재시도 가능 `pending` 작업도 이어서 처리합니다. 작업이 세 번째로 실패하면 `failed`로
종료되어 이후 실행 대상에서 제외됩니다. 예약 시각 뒤에 서버가 재시작되더라도 당일 성공
기록이 없으면 즉시 보충 실행하고, 사이트 차단 등으로 실행이 일시 중단되면 15분 뒤 다시
이어갑니다.

- `CRAWL_DAILY_AT`: KST 실행 시각, 기본값 `02:00`
- `CRAWL_DAILY_MODE`: 크롤링 범위, 기본값 `1d`
- `CRAWL_DAILY_SLEEP`: 요청 간 기본 대기, 기본값 `1.5`
- `CRAWL_DAILY_RETRY_SECONDS`: 미완료 실행 재시도 간격, 기본값 `900`
- `CRAWL_DAILY_STATE_PATH`: 마지막 성공일을 기록할 파일 경로
- `CRAWL_DAILY_LOCK_PATH`: 중복 실행 방지 잠금 파일 경로
- `CRAWL_DAILY_RUN_ON_START`: `true`면 PM2 시작 직후 한 번 실행
- `CRAWL_CONFIG_PATH`: 크롤링 설정 파일 경로
- `CRAWL_PYTHON_BIN`: 크롤러를 실행할 Python 인터프리터 경로

스케줄을 기다리지 않고 한 번 검증하려면 저장소 루트에서 실행합니다.
PM2 일일 워커가 이미 실행 중이면 중복 크롤링을 막기 위해 이 명령은 종료됩니다.

```bash
python3 crawl/daily.py --run-once
```

## 가격 예측

상단의 `가격 예측` 탭에서 모델명을 검색해 suggestion을 선택하고 연식을 입력하면 최신
LightGBM 모델의 예상 게시가격을 확인할 수 있습니다. suggestion에는 학습 데이터의 대표
제조사·카테고리가 함께 들어 있어 `category_name`을 포함한 one-hot feature가 웹 예측에도
적용됩니다. 표시되는 하한·상한은 모델명+연식 입력 조건으로 별도 측정한 web-serving test
MAE를 가감한 참고 범위이며 통계적 신뢰구간은 아닙니다.

PM2 구성은 Python API를 외부에 직접 노출하지 않고 `127.0.0.1:5060`에만 실행합니다. Dashboard
Node API가 로그인 인증을 확인한 다음 로컬 예측 API를 프록시합니다. 실행 전에 prediction
의존성과 승격된 모델 bundle이 필요합니다.

Apple Silicon Mac에서는 x86_64 패키지가 섞인 전역 Python을 피하도록 저장소 루트의
`prediction/.venv`를 사용합니다. PM2는 이 경로가 있으면 자동으로 선택합니다.

```bash
export PATH="$PWD/prediction/.venv/bin:$PATH"
python3 -m prediction.service  # 저장소 루트에서 단독 점검할 때
```

- `PREDICTION_PYTHON_BIN`: 예측 API용 Python 인터프리터. 미지정 시
  `prediction/.venv/bin/python`이 있으면 우선 사용하고, 없으면 `python3` 사용
- `PREDICTION_API_PORT`: 로컬 예측 API 포트, 기본값 `5060`
- `PREDICTION_API_URL`: Dashboard가 호출할 예측 API URL
- `PREDICTION_ARTIFACT_ROOT`: 승격된 가격 모델의 artifact 루트

다른 설정 파일을 쓰려면 `CRAWL_CONFIG_PATH=/path/to/config.json npm run server`처럼 지정할 수 있습니다.

## 로그인

대시보드는 서버 환경변수 또는 소유자 전용 `~/.config/heavyequip-dashboard/api.env`(0600)에서 아래 값을 읽는다. 파일에는 따옴표 없이 변수마다 한 줄로 설정하고, 환경변수가 있으면 이를 우선한다. 각 키는 독립적으로 생성하고 변경 후 대시보드를 재시작한다. DB 설정은 Git에서 제외된 `crawl/config.json`을 사용한다.

- `DASHBOARD_PASSWORD`는 관리자 로그인 전용이다. 16자 이상의 임의 값 또는 명시적으로 설정한 네 자리 PIN을 사용한다. PIN은 서버 전체에서 한 시간 동안 로그인 실패 5회를 허용하며 초과 시 재시도 시간을 반환한다. 설정되지 않으면 서버가 시작되지 않는다.
- `SCANNER_API_SECRET`은 운영 POCZONE 연동, `SCANNER_DEV_API_SECRET`은 개발 연동 전용이다. 각각 32바이트의 별도 난수를 64자리 16진수로 설정한다. 값이 없는 연동은 차단한다.
- POCZONE의 각 서버에는 해당 환경의 값 하나만 `SCANNER_API_SECRET`으로 설정한다. 서버 요청은 `X-Scanner-API-Secret` 헤더를 사용한다. 허용 범위는 `GET /api/prediction/models`, `POST /api/prediction/price`, `GET /api/construction-businesses`이다.
- 브라우저는 로그인 후 HttpOnly 쿠키와 `X-Dashboard-Request` 헤더를 사용한다. 로그아웃, 24시간 경과 또는 대시보드 재시작 시 다시 로그인한다. 운영 쿠키에는 HTTPS가 필요하다.

## 알짜매물 조회 API

`GET /api/v1/deals`는 국내 굴삭기·불도저의 저장된 호가와 예측가를 조회합니다.
로그인한 대시보드에서 조회할 수 있습니다. POCZONE 연동 키에는 권한이 없습니다.

| 쿼리 파라미터 | 설명 |
| --- | --- |
| `startDate`, `endDate` | 최초 수집일 범위. `YYYY-MM-DD` 형식이며 양 끝 날짜를 포함합니다. |
| `days` | 날짜 범위 대신 입력할 수 있는 양의 정수. 한국시간 기준 오늘을 포함해 최근 N일을 조회합니다. |
| `minDiscountPercent` | 필수. 예측가 대비 최소 할인율(%). 0~100이며 소수점 둘째 자리까지 입력할 수 있습니다. |
| `modelName` | 선택. 시스템에 저장된 정규 모델명과 대소문자를 무시해 정확히 일치합니다. |
| `minAskingPriceKrw`, `maxAskingPriceKrw` | 선택. 원 단위의 정수 호가이며 양 끝값을 포함합니다. 한쪽만 지정할 수 있습니다. |
| `limit`, `offset` | 선택. 페이지 크기와 시작 위치입니다. 기본값은 각각 100, 0이고 페이지 크기는 최대 500입니다. |

`days` 또는 `startDate`와 `endDate` 중 한 방식으로 기간을 입력합니다.
할인율 0%에서도 호가가 예측가보다 낮은 매물만 반환합니다.

로그인 후 대시보드에서 사용하는 예시 경로는 `/api/v1/deals?days=30&minDiscountPercent=5&modelName=EW140&maxAskingPriceKrw=100000000`입니다.

고정 기간으로 조회할 때는 `days` 대신 `startDate=2026-12-01`과 `endDate=2026-12-12`를 보냅니다.
응답의 `items`는 최초 수집일, 저장된 할인율, 매물 ID 순으로 각각 내림차순 정렬됩니다.
각 항목에는 `firstCollectedDate`, `modelName`, `askingPriceKrw`, `predictedPriceKrw`, `savingsPercent`, 원문 링크 `link` 등이 포함됩니다.
`count`는 현재 페이지 건수입니다. `nextOffset`이 숫자이면 동일한 조건으로 다음 요청의 `offset`에 그 값을 사용하고, `null`이면 마지막 페이지입니다.
잘못된 조회 조건은 HTTP 400, 인증 실패는 HTTP 401을 반환합니다.

## 국제 사이트 분석

`국제 사이트 분석` 탭은 Machinery Trader, Machineryline, IronPlanet, Ritchie Bros.,
Mascus Global의 공식 목록 진입점과 응답 형식·정렬·페이지네이션·정규화 대상 필드를
한 화면에서 비교합니다. Machineryline과 Mascus Global 공개 목록 수집이 활성화되어 있으며,
MySQL DB가 아직 없어도 분석 카탈로그는 표시됩니다.

캡처 응답은 `crawl.international.parsers.parse_listing_payload()`로 기존 `listings` 형식에
정규화한 다음 `crawl.international.policy`를 통과시킵니다. 완성 건설기계만 허용하며 부품,
타이어, 발전기, 컴프레서, 비계 등은 제외합니다. 가격이 없거나 설정 환율 기준 원화 환산액이
1,000만 원 미만인 매물도 저장하지 않습니다. 판매 통화·판매가·적용 환율·환율 기준일·원화
계산값은 각각 `sale_currency`, `sale_price`, `exchange_rate_krw`, `exchange_rate_date`,
`price_krw`에 저장합니다. 환율과 최저 가격은 `crawl/config.json`의 `international`에서
재정의할 수 있습니다.

초기 백필은 등록일 최신순의 1페이지부터 과거 방향으로 진행하도록 설계했습니다.
`source_sync_state`가 다음 cursor/page를 저장하고, `source_request_log` 및 `crawl_tasks`의
결정적 `request_fingerprint`가 완료된 요청의 재전송을 막습니다. 실제 네트워크 실행기는
요청 지문이 완료된 요청의 재전송을 막습니다. Machineryline은 공개 검색 폼의 `pr0`/`scurr`,
Mascus는 `price.min`과 `createdate_desc`를 요청 자체에 적용하고, 저장 직전 공통 정책으로 다시
검증합니다. `국가·모델 가격` 탭에서는 1,000만 원 이상 국제 매물의 국가·정규화 모델별 평균
가격 막대와 월별 평균 가격 선형 그래프를 볼 수 있습니다.
