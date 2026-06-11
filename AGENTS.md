# AGENTS.md

이 파일은 Coding Agents 에게 주는 프로젝트 가이드. **세션마다 자동 로드되니 새 컨텍스트에서 매번 다시 설명할 필요 없도록 여기에 유지.**

## 컨텍스트를 적게 쓰는 방법

코드 전체를 읽지 말고 먼저 폴더별 **SPEC.md** 를 읽어 필요한 함수만 골라 보기.

| 폴더                   | SPEC                          | 무엇                                                                         |
| ---------------------- | ----------------------------- | ---------------------------------------------------------------------------- |
| `server/services/`     | `server/services/SPEC.md`     | 서비스 모듈 공개 함수 signature + 한 줄 설명                                 |
| `server/routers/`      | `server/routers/SPEC.md`      | FastAPI 엔드포인트 + 헬퍼                                                    |
| `extension/`           | `extension/SPEC.md`           | 사용자 익스텐션 JS (background/content/sidebar)                              |
| `benchmark-extension/` | `benchmark-extension/SPEC.md` | 관리자 익스텐션 JS (background/content/lib/views/panel). DB stats/reset 포함 |
| `bench-viewer/`        | —                             | 정적 결과 시각화 페이지 (`index.html` 을 브라우저에서 직접 열어 사용)        |

실행법은 [`README.md`](./README.md), 설계 명세는 [`spec.md`](./spec.md).

## SPEC 갱신 규칙 (필수)

**모든 코드 변경에 적용**:

1. **공개 함수의 signature 가 바뀌면** 해당 SPEC.md 도 같이 수정
2. **공개 함수가 추가/삭제되면** SPEC.md 에 추가/삭제
3. **모듈 / 파일이 추가/삭제되면** SPEC.md 에 항목 추가/삭제 + 이 파일의 표도 갱신
4. **메시지 타입 (chrome.runtime / port) 이 새로 생기면** 해당 익스텐션 SPEC.md 의 "메시지 타입 인덱스" 갱신
5. **storage 키 / 환경변수 가 추가되면** SPEC.md 또는 README 적절한 곳에 기재
6. **외부 API (`POST /...`) 가 추가/삭제되면** `server/routers/SPEC.md` + README 엔드포인트 표 둘 다

private (`_` prefix) 함수와 한 모듈 내부에서만 쓰는 helper 는 SPEC 에 안 적어도 됨. 외부에서 import 하는 시점부터 공개로 간주.

커밋 메시지에 "spec 갱신" 같은 별도 표시 불필요 — 코드 변경 커밋과 같이 묶어 올림.

## 이 프로젝트의 큰 그림

**두 익스텐션 + 한 서버**:

```
[extension/]                  사용자 에이전트. 자연어 → 액션 실행
[benchmark-extension/]        관리자 도구. 케이스 작성 / 벤치 실행 / 탐색
[server/]                     FastAPI + Qdrant + Neo4j + Postgres
```

핵심 엔드포인트:

- `/plan`, `/plan/strict` — LLM 풀 파이프라인 (site_rules + few-shot + safety)
- `/baseline` — 단일 LLM 호출 (벤치 비교 대상)
- `/navigate` — Qdrant URL 후보 (dense+sparse 하이브리드) + D2Snap target descriptor + 참고용 Neo4j shortestPath + LLM 결정자 + safety 후처리. `/navigate/feedback` 으로 실행 결과 회신 → few-shot 자가 개선
- `/judge` — LLM-as-judge 채점 (judge_tokens 별도)
- `/dom/state`, `/dom/transition` — State와 실행 가능한 전이를 분리 저장
- 응답 공통: `processing_ms` (서버 처리 시간) + `tokens: {prompt, completion, embedding, total}`

DB 사용 현황:

- **Qdrant + Neo4j 는 `/navigate` 전용**. `/plan` 계열은 stateless
- **Qdrant 는 URL (state) 단위**. 1 URL = 1 point (vector = `page_summary` 의 임베딩). DOM element 단위 벡터 인덱싱은 없고, D2Snap-style `target_elements` descriptor를 payload에 함께 저장
- **관리자 익스텐션 탐색 모드 또는 로컬 크롤러**에서만 DB 채워짐
- 길찾기 회귀 평가: `cd server && python -m tools.eval` — eval_cases.json (55케이스, 네이버·정부24·토스) 를 /navigate 로 채점. 재크롤 불필요
- 자세한 건 README "엔드포인트 요약" 표 + spec.md

## 자주 까먹는 것

- `processing_ms` / `tokens` 는 모든 신규 응답 스키마에 들어가야 함 (judge 만 `judge_tokens`)
- 라우트 진입점마다 `metrics.start()` 한 번 부르고 응답에 `metrics.snapshot()` 으로 마무리
- 메인 익스텐션에는 **explore 토글·서버 URL override·DB reset 이 없다** (모두 관리자 익스텐션으로 이동). DB stats 표시는 메인에도 남아 있음
- 결과 시각화는 익스텐션 안이 아니라 `bench-viewer/index.html` (정적 페이지) 에서 함
- `state_id = normalized_url`. DOM 해시는 사용하지 않는다. URL 정책 변경 후 `/admin/reset` 필수
- 그래프 trigger는 표준 accessible name 기반 semantic locator를 우선 사용하고 XPath는 최신 fallback으로만 저장
- 벤치 익스텐션은 ESM service worker (`"type": "module"`) — content script 는 classic
- chrome.downloads + data URL 로 저장 (chrome.downloads 권한 + `~/Downloads/eeum-bench/`)
- MV3 service worker 는 idle 로 죽음 — panel.js 의 `getPort()` lazy reconnect 패턴 유지

## 자주 까먹는 것 (작업 진행 시)

- 사용자가 destructive action(`docker compose down -v`, `git reset --hard` 등) 요청 안 했으면 묻고 진행
- 새 파일 만들기보다 기존 파일 수정 우선
- 주석 없는 게 기본. WHY 가 비자명할 때만 한 줄 (자세한 docstring 금지)
- 결정 사항 따로 받기 전에 함부로 destructive operation 안 함
