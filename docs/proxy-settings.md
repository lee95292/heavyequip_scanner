# 수집기별 프록시 설정

| 수집 작업 | 환경변수 | 운영 설정 위치 |
|---|---|---|
| 국내 정기 수집 | `HEAVYEQUIP_PROXY_URL` | 선택 사항. 실행 인자 `--proxy`가 우선하며, 두 값이 모두 없으면 기존 직접 연결을 유지합니다. |
| 집중 스캔 | `GREEN_PROXY_URL` | `FOCUS_ENV_PATH`가 가리키는 파일 |
| 해외 수집 | `INTERNATIONAL_HTTP_PROXY` | `~/.config/heavyequip-international/proxy.env` |

집중 스캔과 해외 수집은 각 프로세스의 환경변수를 먼저 읽습니다. 미설정 시 위의 전용 파일에서 같은 이름의 값을 읽고, 유효한 프록시가 없으면 수집을 중단합니다. 운영 서버에서는 저장소 밖의 비공개 디렉터리에 `키=값` 형식으로 저장하고 파일 권한을 600으로 유지합니다. `crawl/config.json`의 이전 `international.http_proxy` 값은 제거하세요. 변경 후 해당 수집기를 재시작하고 응답 상태를 확인합니다.
