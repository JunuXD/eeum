# benchmark-extension/ — 관리자 익스텐션 함수 명세

별도 MV3 익스텐션. 케이스 작성 / 배치 실행 / judge 채점 / DB stats·reset / DB 채우기 (탐색 모드).

`~/Downloads/eeum-bench/{cases,runs}/*.json` 으로 저장. 결과 시각화는 `bench-viewer/index.html` (정적 페이지) 로 분리.

## `config.js`
- `self.EEUM_BENCH_CONFIG`
  - `SERVER_URL: string`
  - `DOWNLOAD_PREFIX: string` (기본 `"eeum-bench"`)
  - `INSPECTOR_COLOR: string`
  - `ACTION_DELAY_MS: number`

## `manifest.json` 필수 권한
`activeTab, storage, scripting, sidePanel, downloads, tabs` + `host_permissions: ["<all_urls>"]`
service_worker `"type": "module"` (ESM import 사용)

## `background.js` — service worker (ESM)
```js
import { saveCase, saveRun, saveSnapshot } from "./lib/storage.js";
import { callPlan, callBaseline, callJudge, callDomCheck, callDomUpload, callAdminStats, callAdminReset } from "./lib/api.js";
```

### 메시지 라우팅
- `chrome.runtime.onConnect` (`name: "bench-panel"`) → `handlePanelMessage(port, msg)`
- `chrome.runtime.onMessage` (content script 단발성):
  - `BENCH_TARGET_PICKED` / `BENCH_INSPECT_CANCELLED` → panel 으로 forward
  - `BENCH_STATE_CHANGED` → `handleStateChanged` (탐색 모드 ON 시 /dom/upload)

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
- `BENCH_EXPLORE_TOGGLE` / `BENCH_EXPLORE_STATE` — chrome.storage `bench_explore` 토글/조회
- `BENCH_DB_STATS` → `callAdminStats()` → `DB_STATS_RESULT`
- `BENCH_DB_RESET` → `callAdminReset()` → `DB_RESET_RESULT`

### 실행 루프
- `RUN_MODES = ["eeum", "baseline"]` — 케이스마다 두 모드 연속 실행 (단일 모드 옵션 없음)
- `runCases(port, {cases, runJudge, eeumEndpoint})` — `eeumEndpoint` 는 eeum 모드가 호출할 엔드포인트 (현재 `/plan` 만 노출. 향후 `/plan/strict` 등 추가 가능). 케이스 순회, 각 케이스 안에서 `RUN_MODES` 만큼 `runSingleCase` 호출. 메시지: `RUN_STARTED` (modes 배열 + eeum_endpoint 포함) / `RUN_PROGRESS` / `RUN_CASE_DONE` / `RUN_FINISHED`. 끝나면 `saveRun(runObj)`
- `runSingleCase(c, mode, runJudge, eeumEndpoint='/plan') -> result` — URL navigate → snapshotTab (stale 체크) → mode 에 따라 `eeumEndpoint` or `/baseline` → 액션 자동 실행 → `BENCH_PAGE_SUMMARY` → `/judge`. result = `{case_id, category, mode, endpoint, stale, processing_ms, tokens, actions, explanation, post_summary, target_hit, outcome_match, safety_correct, composite, reasoning, judge_tokens, judge_error}` (`category` 는 케이스에서 복사)

`runObj` 구조: `{run_id, started_at, finished_at, modes: ["eeum","baseline"], eeum_endpoint, results: [...2N], summary: {n_cases, by_mode: {eeum: {n, n_scored, avg_*, total_tokens}, baseline: {...}}, total_tokens}}`

### 탐색 모드
- `handleStateChanged(payload)` — `bench_explore` ON 일 때만. `/dom/check` cache_miss 면 `/dom/upload` + `EXPLORE_CAPTURED` 패널 알림

## `content.js` — 모든 페이지에 주입
`window.__EEUM_BENCH_LOADED__` 가드. config + lib/dom_capture 가 먼저 로드돼야 함 (`self.EEUM_DOM` 의존).

### 라벨링 인스펙터
- `startInspect()` / `stopInspect()` — hover/click/keydown 리스너 토글
- hover 시 `moveInspectOverlay(rect)`, click 시 `summarizeEl(el)` → `BENCH_TARGET_PICKED` 전송
- ESC 키 → `BENCH_INSPECT_CANCELLED`

### 액션 실행 (벤치 자동 모드)
- `executeOne(action)` — `await_*` / `wait_for_user` / `site_search` 는 `{ok: true, deferred: true}` 로 기록만, 멈추지 않음. navigate / click / click_text / type / select / scroll / highlight 는 즉시 실행
- `findByText(text, elements)`

### 탐색 자동 감지 (`bench_explore` ON 시 의미)
- `pushStateChanged(reason)` — DOM snapshot 후 state_id 변경됐으면 `BENCH_STATE_CHANGED` 전송. **광고/타이머 노이즈 차단**: `reason in {url, initial}` (페이지 전환/첫 진입) 이거나 직전 500ms 안에 클릭 trigger 가 있을 때만 emit. 그 외(`container`/`count` 인데 클릭 없음) 는 skip — `lastStateId` 도 안 바꿔서 referrer 가 직전 사용자 state 를 가리키도록 유지
- `scheduleSnapshot(reason, delay=250)` — debounce
- URL 변화 (`pushState/replaceState/popstate/hashchange`) → 100ms 후 스냅샷
- MutationObserver: main/dialog/tabpanel 컨테이너 교체 OR 인터랙션 요소 수 ±5 변화
- click capture-phase 리스너 → `pendingTriggerXpath` 500ms 윈도우 유지

### 페이지 요약
- `pageSummary()` — `{url, title, headings (h1~h3 8개), visible_text (800자)}` (judge 의 post_dom_summary 입력)

### 메시지 핸들러
- `BENCH_START_INSPECT` / `BENCH_STOP_INSPECT` / `BENCH_SNAPSHOT` / `BENCH_EXECUTE_ACTION` / `BENCH_PAGE_SUMMARY`

## `lib/dom_capture.js` — 공유 DOM 추출
`self.EEUM_DOM` 글로벌. content script 에서만 사용.
- `getXPath(el) -> string`
- `extractElements() -> DomElement[]` (내부 참조 `_el` 포함)
- `stripInternal(elements) -> 직렬화 가능 배열`
- `computeDomHash(elements) -> string` — SHA-256 앞 16자
- `makeStateId(url, hash) -> string` — `"{url}|{hash}"`
- `snapshot() -> {url, title, dom_hash, state_id, elements}`
- `findElementByXPath(xpath) -> Element | null`
- `SELECTOR` — `"button, input, select, textarea, a, [role], [aria-label]"`

## `lib/storage.js` — chrome.downloads wrapping (ESM exports)
- `saveCase(caseObj) -> Promise<downloadId>` — `eeum-bench/cases/<slug>_<site>_<id>.json`
- `saveRun(runObj) -> Promise<downloadId>` — `eeum-bench/runs/<slug>_<mode>_<id>.json`
- `saveSnapshot(prefix, snapshotObj) -> Promise<downloadId>` — `eeum-bench/snapshots/<slug>_<prefix>.json`

내부: data URL + conflictAction `"overwrite"` + saveAs `false`.

## `lib/api.js` — 서버 호출 (ESM exports)
- `callPlan({endpoint='/plan', query, currentUrl, currentElements}) -> Promise<PlanResponse>` — `endpoint` 로 `/plan/strict` 등 분기 가능
- `callBaseline({query, url, elements, history}) -> Promise<BaselineResponse>`
- `callJudge({query, groundTruth, systemResponse, postDomSummary}) -> Promise<JudgeResponse>`
- `callDomCheck({stateId, url, domHash}) -> Promise<DomCheckResponse>`
- `callDomUpload(payload) -> Promise<DomUploadResponse>`
- `callAdminStats() -> Promise<{qdrant_points, neo4j_states, neo4j_edges}>` — `GET /admin/stats`
- `callAdminReset() -> Promise<{...}>` — `POST /admin/reset`

## `panel/panel.js` — 사이드패널 ESM entry
- `connect()` — 새 port + onMessage 디스패치 + onDisconnect 핸들러
- `getPort()` — lazy, disconnect 시 재연결
- `subscribe(fn) -> unsubscribe` — 모든 view 가 등록
- `send(msg)` — try/retry pattern (SW idle 종료 대비)
- `ctx = {send, subscribe}` 를 각 view 에 주입

### 탭 4개 초기화
`buildCaseBuilder(ctx)`, `buildRunner(ctx)`, `buildExplorer(ctx)`, `buildDashboard(ctx)`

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
- `buildExplorer(ctx)` — 토글 + 캡처 카운트
- panel id: `explore-toggle-btn, explore-status`
- subscribe: `EXPLORE_STATE, EXPLORE_CAPTURED`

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
- `BENCH_START_INSPECT, BENCH_STOP_INSPECT, BENCH_CAPTURE_SNAPSHOT, BENCH_SAVE_CASE, BENCH_RUN_CASES, BENCH_EXPLORE_TOGGLE, BENCH_EXPLORE_STATE, BENCH_DB_STATS, BENCH_DB_RESET`

background → panel:
- `TARGET_PICKED, INSPECT_CANCELLED, SNAPSHOT_RESULT, CASE_SAVED, RUN_STARTED, RUN_PROGRESS, RUN_CASE_DONE, RUN_FINISHED, EXPLORE_STATE, EXPLORE_CAPTURED, DB_STATS_RESULT, DB_RESET_RESULT, ERROR`

content ↔ background:
- request: `BENCH_START_INSPECT, BENCH_STOP_INSPECT, BENCH_SNAPSHOT, BENCH_EXECUTE_ACTION, BENCH_PAGE_SUMMARY`
- 단발: `BENCH_TARGET_PICKED, BENCH_INSPECT_CANCELLED, BENCH_STATE_CHANGED`
