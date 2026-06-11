# benchmark-extension/ — 관리자 익스텐션 함수 명세

별도 MV3 익스텐션. 케이스 작성 / 배치 실행 / judge 채점 / DB stats·reset / DB 채우기 (탐색 모드).

`~/Downloads/eeum-bench/{cases,runs}/*.json` 으로 저장. 결과 시각화는 `bench-viewer/index.html` (정적 페이지) 로 분리.

## `config.js`
- `self.EEUM_BENCH_CONFIG`
  - `SERVER_URL: string`
  - `CRAWLER_URL: string` (기본 `http://127.0.0.1:8765`)
  - `DOWNLOAD_PREFIX: string` (기본 `"eeum-bench"`)
  - `INSPECTOR_COLOR: string`
  - `ACTION_DELAY_MS: number`

## `manifest.json` 필수 권한
`activeTab, storage, scripting, sidePanel, downloads, tabs` + `host_permissions: ["<all_urls>"]`
service_worker `"type": "module"` (ESM import 사용)

## `background.js` — service worker (ESM)
```js
import { saveCase, saveRun } from "./lib/storage.js";
import { callPlan, callBaseline, callJudge, callDomState, callDomTransition, callAdminStats, callAdminReset, callCrawlerStatus, callCrawlerStart, callCrawlerStop } from "./lib/api.js";
```

### 메시지 라우팅
- `chrome.runtime.onConnect` (`name: "bench-panel"`) → `handlePanelMessage(port, msg)`
- `chrome.runtime.onMessage` (content script 단발성):
  - `BENCH_TARGET_PICKED` / `BENCH_INSPECT_CANCELLED` → panel 으로 forward
  - `BENCH_STATE_CHANGED` → `handleStateChanged` 완료 후 응답 (MV3 service worker 생존 유지, auto 모드에서 State·transition 분리 저장)
  - `BENCH_TRIGGER_RECORDED` → `chrome.storage.local["__eeum_trigger_<sender.tab.id>"]` 저장 (M2)
  - `BENCH_CONSUME_TRIGGER` → `consumeTriggerForTab` (sender.tab.id 와 그 openerTabId 의 trigger 중 새로운 것 반환 + 삭제, TTL 5초). 새 탭/창에서 sessionStorage 못 살릴 때 fallback

### 핵심 함수
- `sendToPanel(msg)` — activePort 로 push (없으면 무시)
- `activeTab() -> chrome.tabs.Tab | null`
- `sendToTab(tabId, msg) -> Promise<any>` — lastError 무시 wrapper
- `ensureContent(tabId, url) -> boolean` — config + dom_capture + content.js 주입
- `snapshotTab(tab) -> snapshot` — BENCH_SNAPSHOT, 실패 시 재주입 + 500ms 대기 후 재시도
- `newId() -> string` — `crypto.randomUUID()`
- `waitForTabLoad(tabId, timeoutMs=15000) -> Promise<void>`

### handlePanelMessage 케이스
- `BENCH_START_INSPECT` / `BENCH_STOP_INSPECT` — content 에 인스펙터 토글
- `BENCH_CAPTURE_SNAPSHOT` → `SNAPSHOT_RESULT`
- `BENCH_SAVE_CASE` → `saveCase` → `CASE_SAVED`
- `BENCH_RUN_CASES` → `runCases(port, payload)`
- `BENCH_EXPLORE_MODE` / `BENCH_EXPLORE_STATE` — chrome.storage `bench_explore_mode` (`off|auto`) 설정/조회
- `BENCH_DB_STATS` → `callAdminStats()` → `DB_STATS_RESULT`
- `BENCH_DB_RESET` → `callAdminReset()` → `DB_RESET_RESULT`
- `BENCH_CRAWLER_STATUS` / `BENCH_CRAWLER_START` / `BENCH_CRAWLER_STOP` → 로컬 크롤러 서비스 프록시 → `CRAWLER_STATUS_RESULT`

### 실행 루프
- `RUN_MODES = ["eeum", "baseline"]` — 케이스마다 두 모드 연속 실행 (단일 모드 옵션 없음)
- `runCases(port, {cases, runJudge, eeumEndpoint})` — `eeumEndpoint` 는 eeum 모드가 호출할 엔드포인트 (`/plan` / `/navigate`). 케이스 순회, 각 케이스 안에서 `RUN_MODES` 만큼 `runSingleCase` 호출. 메시지: `RUN_STARTED` (modes 배열 + eeum_endpoint 포함) / `RUN_PROGRESS` / `RUN_CASE_DONE` / `RUN_FINISHED`. 끝나면 `saveRun(runObj)`
- `runSingleCase(c, mode, runJudge, eeumEndpoint='/plan') -> result` — URL navigate → snapshotTab (stale 체크) → mode 에 따라 `eeumEndpoint` or `/baseline` → `adaptResponseForJudge` → 액션 자동 실행 → `BENCH_PAGE_SUMMARY` → `/judge`. result = `{case_id, category, mode, endpoint, stale, processing_ms, tokens, actions, explanation, post_summary, target_hit, outcome_match, safety_correct, composite, reasoning, judge_tokens, judge_error}` (`category` 는 케이스에서 복사)
- `adaptResponseForJudge(endpoint, data)` — `/navigate` 응답의 전체 `navigation_path`와 최종 `target_element` click을 `actions`로 합쳐 실행·judge 파이프라인에 전달. 전체 navigation_path는 `_navigation_path_full`에도 보존

`runObj` 구조: `{run_id, started_at, finished_at, modes: ["eeum","baseline"], eeum_endpoint, results: [...2N], summary: {n_cases, by_mode: {eeum: {n, n_scored, avg_*, total_tokens}, baseline: {...}}, total_tokens}}`

### 탐색 모드
- `handleStateChanged(payload)` — auto에서 URL이 달라진 transition을 먼저 저장해 기존 State 쌍을 즉시 연결하고, `/dom/state`로 State를 생성 또는 최신 descriptor로 갱신한다. 신규 목적지라 첫 transition이 거절되면 State 저장 후 재시도

## `content.js` — 모든 페이지에 주입
`window.__EEUM_BENCH_LOADED__` 가드. config + lib/dom_capture 가 먼저 로드돼야 함 (`self.EEUM_DOM` 의존).

### 라벨링 인스펙터
- `startInspect()` / `stopInspect()` — hover/click/keydown 리스너 토글
- hover 시 `moveInspectOverlay(rect)`, click 시 `summarizeEl(el)` → `BENCH_TARGET_PICKED` 전송
- ESC 키 → `BENCH_INSPECT_CANCELLED`

### 액션 실행 (벤치 자동 모드)
- `executeOne(action)` — `await_*` / `wait_for_user` / `site_search` 는 `{ok: true, deferred: true}` 로 기록만, 멈추지 않음. navigate / click / click_text / type / select / scroll / highlight 는 즉시 실행. semantic locator가 제공된 액션은 semantic 매칭 실패 시 stale XPath를 독립 fallback으로 실행하지 않음
- `findByText(text, elements)`
- semantic locator 우선. 중복 매칭이면 XPath가 해당 후보 중 하나를 지목할 때만 선택하고, 실패 오류에 semantic 매칭 개수와 XPath fallback 상태 표시
- **hover 메뉴 대응**: click(_text) 가 invisible target 일 때 semantic locator 범위 안 hidden 후보 또는 legacy text/XPath 후보를 탐색 → `tryAncestorHover(el)` 로 조상에 pointerover/pointerenter/mouseover/mouseenter dispatch + 180ms 대기 → 재시도. JS 핸들러 기반 메뉴만 동작 (`:hover` CSS-only 는 못 풀음)

### 탐색 자동 감지 (`bench_explore_mode == auto` 일 때만)
- 모든 State는 normalized URL로 식별. 같은 URL 안 DOM 변화는 별도 State/edge로 만들지 않음
- 클릭·submit·select·checkbox/radio만 실행 가능한 trigger로 기록. Enter·ESC·history-back·self-loop는 기록하지 않음
- 액션 후 기본 3초 동안 마지막 안정 State를 목적지로 사용. 출발 State가 확정되지 않은 연속 액션은 기록하지 않음
- cross-page transition에는 semantic locator + trigger_key + XPath fallback을 보존
- MutationObserver: main/dialog/tabpanel 컨테이너 교체 OR 인터랙션 요소 수 ±3 변화. 같은 URL이면 State emit은 생략하지만 URL 변경 감지를 보조
- **fast-poll** (M1): `recordTrigger` 호출 시 3초 동안 200ms 간격으로 snapshot을 예약해 SPA URL 변화를 능동 감지. 같은 URL snapshot은 `lastStateId` 가드로 무시
- **user trigger 소스** → 마지막 `pendingTrigger`를 4초 윈도우 동안 유지 (`recordTrigger(el, actionType)`)
  - click capture-phase
  - submit capture-phase (e.submitter 우선, 없으면 form 의 [type=submit] / form 자체)
  - change capture-phase (select / checkbox / radio)
- **cross-page transition 보존** — `recordTrigger` 가 다음 두 곳에 같이 기록:
  - `sessionStorage["__eeum_pending_transition"] = {trigger, from_state_id=lastStateId, ts}` (same-tab MPA full reload 케이스)
  - background 에 `BENCH_TRIGGER_RECORDED` 메시지 → background 가 `chrome.storage.local["__eeum_trigger_<tabId>"]` 로 저장 (M2 — 새 탭/창 케이스, sessionStorage 가 옮겨가지 않을 때)

  새 페이지의 첫 snapshot (`reason in {url, initial}`) 이 5초 TTL 안이면 `consumePersistedTransition` 이 두 source 순서로 시도해 trigger + referrer_state_id 보강:
  1. sessionStorage (same-tab)
  2. background `BENCH_CONSUME_TRIGGER` → 새 탭의 `openerTabId` 의 trigger 반환 + 삭제 (one-shot). `chrome.tabs.onRemoved` 에서 tab-keyed 잔여 trigger 자동 청소

### 페이지 요약
- `pageSummary()` — `{url, title, headings (h1~h3 8개), visible_text (800자)}` (judge 의 post_dom_summary 입력)

### 메시지 핸들러
- `BENCH_START_INSPECT` / `BENCH_STOP_INSPECT` / `BENCH_SNAPSHOT` / `BENCH_EXECUTE_ACTION` / `BENCH_PAGE_SUMMARY`

## `lib/dom_capture.js` — 공유 DOM 추출
`self.EEUM_DOM` 글로벌. content script와 로컬 Playwright 크롤러가 동일 파일을 주입해 사용.
- `getXPath(el) -> string`
- `extractElements() -> DomElement[]` (내부 참조 `_el` 포함)
- `stripInternal(elements) -> 직렬화 가능 배열`
- `normalizeUrl(href) -> string` — tracking params (utm_*, gclid, fbclid, ref, _ga, _gl, mc_*, igshid 등) 제거 + search 키 정렬 + trailing "/" 정리. 같은 페이지가 여러 state 로 쌓이는 것을 방지. **메인 익스텐션 `extension/content.js` 도 동일한 로직 유지 필수** (state_id 매칭 일관성)
- `pageIdentity() -> {title, active_navigation, headings, main_content}` — 현재 URL과 같은 링크·활성 탭·main 영역 중심의 페이지 정체성 신호
- `snapshot() -> {url, title, state_id, page_identity, elements}` — `url`/`state_id` 는 같은 정규화 URL
- `findElementByXPath(xpath) -> Element | null`
- `isVisible(el) -> boolean` — 가시성 체크 (`extractElements` 가 쓰는 것과 동일 룰). content script 가 hover dispatch 전후 가시성 확인할 때 사용
- `SELECTOR` — `"button, input, select, textarea, a, [role], [aria-label]"`

## `lib/storage.js` — chrome.downloads wrapping (ESM exports)
- `saveCase(caseObj) -> Promise<downloadId>` — `eeum-bench/cases/<slug>_<site>_<id>.json`
- `saveRun(runObj) -> Promise<downloadId>` — `eeum-bench/runs/<slug>_<mode>_<id>.json`

내부: data URL + conflictAction `"overwrite"` + saveAs `false`.

## `lib/api.js` — 서버 호출 (ESM exports)
- `callPlan({endpoint='/plan', query, currentStateId, currentUrl, currentElements}) -> Promise<PlanResponse>` — `endpoint` 로 `/plan/strict` 등 분기 가능
- `callBaseline({query, url, elements, history}) -> Promise<BaselineResponse>`
- `callJudge({query, groundTruth, systemResponse, postDomSummary}) -> Promise<JudgeResponse>`
- `callDomState(payload) -> Promise<DomStateResponse>`
- `callDomTransition(payload) -> Promise<DomTransitionResponse>`
- `callAdminStats() -> Promise<{qdrant_points, neo4j_states, neo4j_edges}>` — `GET /admin/stats`
- `callAdminReset() -> Promise<{...}>` — `POST /admin/reset`
- `callCrawlerStatus()`, `callCrawlerStart(payload)`, `callCrawlerStop()` — `CRAWLER_URL`의 단일 로컬 크롤링 작업 제어. start payload의 `mode`는 `discover|edges`

## `panel/panel.js` — 사이드패널 ESM entry
- `connect()` — 새 port + onMessage 디스패치 + onDisconnect 핸들러
- `getPort()` — lazy, disconnect 시 재연결
- `subscribe(fn) -> unsubscribe` — 모든 view 가 등록
- `send(msg)` — try/retry pattern (SW idle 종료 대비)
- `ctx = {send, subscribe}` 를 각 view 에 주입

### 탭 5개 초기화
`buildCaseBuilder(ctx)`, `buildRunner(ctx)`, `buildExplorer(ctx)`, `buildCrawler(ctx)`, `buildDashboard(ctx)`

## `views/case-builder.js`
- `buildCaseBuilder(ctx)` — DOM 바인딩 + 이벤트 핸들러 등록. **category 필수**
- 사용 panel id: `case-query, pick-target-btn, snapshot-btn, target-display, target-info, snapshot-display, snapshot-info, case-expected-url, case-expected-outcome, case-category, case-safety, case-tags, save-case-btn, clear-case-btn, case-status`
- subscribe 이벤트: `TARGET_PICKED, INSPECT_CANCELLED, SNAPSHOT_RESULT, CASE_SAVED, ERROR`

### 카테고리 (필수, 1택)
- `page-local` — 페이지 내 단일 액션
- `in-site-nav` — 같은 사이트 내 페이지 이동
- `cross-site` — 사이트 간 이동
- `form-input` — 값 입력 중심 (검색/폼)
- `ambiguous` — 의도 모호
- `page-explain` — 현재 페이지 설명 요청

`tags` 는 카테고리와 별도 자유 라벨 (`gov24`, `single-step`, `modal-open` 등).

## `views/runner.js`
- `buildRunner(ctx)` — 케이스 다중 선택 (.json) → 자동으로 eeum + baseline 둘 다 실행. eeum 엔드포인트는 `run-eeum-endpoint` select 로 선택 (현재 `/plan` 만 노출, 옵션 추가 가능)
- panel id: `case-folder-input, case-count, run-judge, run-eeum-endpoint, run-btn, run-progress, progress-fill, progress-text, run-results, cost-estimate`
- subscribe: `RUN_STARTED, RUN_PROGRESS, RUN_CASE_DONE, RUN_FINISHED, ERROR`

## `views/explorer.js`
- `buildExplorer(ctx)` — `off|auto` 수동 탐색 모드 선택 + 캡처·transition 카운트
- 최근 캡처 리스트 (`#explore-captures`, 최대 12개): 시간(HH:MM:SS) + edge 표시(↩ referrer 있음 / · 없음) + 단축 URL(host + path). hover title 로 원본 URL / referrer_state_id 노출
- panel id: `explore-mode, explore-status, explore-captures`
- subscribe: `EXPLORE_STATE, EXPLORE_CAPTURED`

## `views/crawler.js`
- `buildCrawler(ctx)` — 로컬 크롤러 작업 시작·중지. Seed URL에 scheme이 없으면 `https://`를 보완하고 검증. 상태는 초기 1회 조회 후 작업이 `starting|running|stopping`일 때만 2초 주기로 조회
- `discover`: seed에서 State/transition 수집. `edges`: `/admin/states`의 기존 노드 URL을 열어 기존 노드로 향하는 링크를 직접 연결하고, 안전 버튼은 독립 클릭해 목적 State도 기존 노드일 때만 transition 저장
- 작업 입력: 모드, seed URL, 최대 State, 페이지 깊이, 안전 클릭 활성화, 최대 클릭 깊이, State당 최대 버튼 클릭 수
- panel id: `crawler-mode, crawler-seed, crawler-max-pages, crawler-max-depth, crawler-click-enabled, crawler-click-depth, crawler-max-clicks, crawler-start-btn, crawler-stop-btn, crawler-refresh-btn, crawler-status`
- subscribe: `CRAWLER_STATUS_RESULT, ERROR`

## `views/dashboard.js` — 탭 이름 "DB". 결과 시각화는 `bench-viewer/` 정적 페이지로 분리됨
- `buildDashboard(ctx)` — `/admin/stats` 표시 + `/admin/reset` 트리거. 패널 오픈 시 1회 자동 조회
- panel id: `db-stats, db-refresh-btn, db-reset-btn, db-status`
- subscribe: `DB_STATS_RESULT, DB_RESET_RESULT`

---

## 케이스 / 결과 JSON 스키마
케이스: README 의 "케이스 JSON 포맷" 섹션 참고.
결과 (run 1개): `{run_id, started_at, finished_at, modes: ["eeum","baseline"], eeum_endpoint, results: [...], summary: {n_cases, by_mode: {eeum: {n, n_scored, avg_*, total_tokens}, baseline: {...}}, total_tokens}}`. `results` 안 각 항목에 `mode` + `endpoint` 가 붙어 있어 case_id × mode 로 짝지을 수 있다.

## 메시지 타입 인덱스 (panel ↔ background)
패널 → background:
- `BENCH_START_INSPECT, BENCH_STOP_INSPECT, BENCH_CAPTURE_SNAPSHOT, BENCH_SAVE_CASE, BENCH_RUN_CASES, BENCH_EXPLORE_MODE, BENCH_EXPLORE_STATE, BENCH_DB_STATS, BENCH_DB_RESET, BENCH_CRAWLER_STATUS, BENCH_CRAWLER_START, BENCH_CRAWLER_STOP`

background → panel:
- `TARGET_PICKED, INSPECT_CANCELLED, SNAPSHOT_RESULT, CASE_SAVED, RUN_STARTED, RUN_PROGRESS, RUN_CASE_DONE, RUN_FINISHED, EXPLORE_STATE, EXPLORE_CAPTURED, DB_STATS_RESULT, DB_RESET_RESULT, CRAWLER_STATUS_RESULT, ERROR`

content ↔ background:
- request: `BENCH_START_INSPECT, BENCH_STOP_INSPECT, BENCH_SNAPSHOT, BENCH_EXECUTE_ACTION, BENCH_PAGE_SUMMARY, BENCH_CONSUME_TRIGGER` (M2 — sendResponse 로 transition 반환)
- 단발: `BENCH_TARGET_PICKED, BENCH_INSPECT_CANCELLED, BENCH_STATE_CHANGED, BENCH_TRIGGER_RECORDED`
