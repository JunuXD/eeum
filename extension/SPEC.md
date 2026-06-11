# extension/ — 사용자 익스텐션 함수 명세

MV3 sidePanel. 일상 사용자가 자연어 요청을 입력하면 액션 실행. **DB 채우기·서버 주소 변경은 여기 없음** (관리자 익스텐션으로 분리됨).

## `config.js`
- `self.EEUM_CONFIG` 글로벌
  - `SERVER_URL: string` — 변경 시 코드 수정 (UI override 없음)
  - `ACTION_DELAY_MS: number` — 액션 사이 기본 대기

## `background.js` — service worker
세션·서버 호출·액션 실행 오케스트레이션. ESM 아닌 classic script.

### 세션
- `getSession()` / `saveSession(id, expires_at)` / `clearSession()` — chrome.storage.local
- `getKnownSessions()` / `registerKnownSession(id)` / `unregisterKnownSession(id)` — 다중 세션 목록 관리

### 설정
- `getPlanningEndpoint()` — `/plan` / `/plan/strict` / `/navigate` 중 사이드패널 설정값
- `getServerUrl()` — `CFG.SERVER_URL` 그대로 반환 (trailing slash 제거)

### 서버 호출
- `postJSON(path, body)` / `getJSON(path)` / `deleteJSON(path)` — fetch wrapper. 401/429 처리
- `callPlan(query, snapshot)` — endpoint 선택. `/navigate`에서는 navigation path click을 `await_*`로 변환하고 최종 `target_element`를 semantic locator + XPath 기반 `await_click`로 추가. 서버의 내부 reasoning은 노출하지 않고 resolution·notice·실행 행동으로 사용자 안내를 생성. `needs_clarification`/`page_explain`이면 액션 없이 notice 표시
- `observeNavigation(tabId, beforeUrl, graceMs)` — **이동 여부를 예측이 아닌 관찰로 판단**. 클릭류 액션 후 grace(휴리스틱 hint 시 4s, 아니면 1.2s) 동안 loading 전환/URL 변경을 보면 로드 완료 대기, 없으면 에러 없이 다음 단계 (같은 URL 클릭의 가짜 타임아웃 에러와 JS 이동 버튼의 레이스 둘 다 제거)
- `tryReplan(query, tabId, port)` — **도착 후 재계획**. 요소 액션 매칭 실패 시 현재 페이지 fresh snapshot 으로 같은 query 를 1회 재질의 후 이어서 실행 (`runActions` 의 `opts.replanned` 플래그로 1회 제한)
- `watchOpenedTabs(openerTabId)` / `waitForTabUrl(tabId)` — **현재 탭 고정**. 사이드패널이 창 단위라 새 창/탭으로 흐름이 빠지면 안내가 안 보임. content.js 가 클릭 직전 anchor/form 의 `target` 을 `_self` 로 바꿔 새 탭을 원천 차단하고, 그래도 window.open 류로 새 탭이 뜨면 background 가 그 URL 을 현재 탭으로 끌어오고(생성 탭 전부 닫음) 로드 대기 후 계속 진행

### 활성 탭 / content script
- `getActiveTabId()`, `sendToTab(tabId, msg)`, `ensureContentScript(tabId)`, `fetchCurrentSnapshot(tabId)` — content script 미주입 시 자동 inject + REQUEST_DOM_SNAPSHOT
- `isRestrictedUrl(url)` — `chrome://`, `chrome-extension://` 등

### restricted 페이지
- `handleRestrictedPage(tabId, query, port)` — 빈 elements 로 plan 호출 → 첫 액션이 navigate 면 `chrome.tabs.update` 로 직접 이동 → 정상 페이지에서 다시 일반 흐름

### 액션 실행
- `runActions(actions, tabId, port)` — 순회 실행. 링크 클릭 이동도 새 문서 전환과 로드 완료를 확인한 뒤 content script를 재주입하고 다음 액션 실행. `await_click` 직전에 대상 안내를 표시하며 await_* 와 wait_for_user 처리. graph transition 메타가 있는 액션은 `/dom/transition/result`로 성공/실패 기록
- `deferClickAction(a)` — click/click_text/type/select → await_*
- `navigateTabAndWait(tabId, url, timeoutMs)` — tabs.update + load 완료 대기
- `instructionFor(action)` — await_* 액션의 사용자 안내문

### 대화 로그
- `postLog(role, content)` — POST /conversations/log + last_url 동기화
- `getActiveTabUrl()`, `notifySidebar(port, msg)` — 사이드패널에 보내는 메시지는 자동으로 DB 에도 기록 (`logFromOutgoing`)
- `describeAction(action)` — XPath·내부 식별자 없이 사용자에게 보여줄 한 줄 행동 요약

### cross-site 감지
- `_hostnameOf(url)` — URL → hostname
- `looksLikeCrossSiteIntent(query, currentUrl)` — query 에 site_rules 키워드/별칭 등장 + 현재 페이지 호스트 다름

### /navigate 실행 피드백 (few-shot 자가 개선)
- `navFeedbackCtx` — callPlan 이 /navigate 응답의 `navigation_id` 보관
- `postNavigateFeedback({completed, abandoned, rating}, tabId)` — 완료/중단 시 도착 URL 과 함께 POST /navigate/feedback. 실패해도 본 흐름 영향 없음
- AUTOMATION_COMPLETE payload 에 `navigation_id` 동봉 → 사이드바가 완료 버블에 👍/👎 버튼 표시

### 메시지 수신
- `chrome.runtime.onConnect` → 사이드패널 port. `USER_MESSAGE` / `RATE_NAVIGATION` (👍/👎 → POST /navigate/feedback rating) 처리
- (STATE_CHANGED 핸들러는 제거됨 — 관리자 익스텐션으로 이전)

## `content.js` — 모든 페이지에 주입
IIFE, exports 없음. background 가 보내는 단발성 메시지만 처리.

### 메시지 핸들러
- `REQUEST_DOM_SNAPSHOT` → 현재 페이지 elements + normalized URL 기반 state_id 반환
- `EXECUTE_ACTION` → 단일 액션 실행
- `USER_CONTINUED` → wait_for_user/await_type/await_select 중인 promise resolve

### DOM 추출
- `getXPath(el)` — `/html/body/.../tag[idx]` 형식
- `extractElements()` — `button, input, select, textarea, a, dialog, [role], [aria-label], [aria-modal], [aria-expanded]` 중 visible + meaningful (wrapper 의 leaf 우선)
- `normalizeUrl(href)` — tracking params 제거 + trailing `/` 정리 + search 키 정렬. 관리자 익스텐션 `dom_capture.js` 의 동명 함수와 동일 로직 (state_id 매칭 일관성)
- `REQUEST_DOM_SNAPSHOT` 응답의 `url` / `state_id` 는 동일한 정규화 URL
- `REQUEST_DOM_SNAPSHOT`은 title/현재 URL 링크·활성 탭/main 제목·콘텐츠를 조합한 `page_identity`도 포함
- 요소별 `semantic_locator`, XPath, id/class/href 등 타겟 보존용 속성과 선택·overlay 신호를 캡처

### 액션 실행
- `executeOne(action)` — navigate/click/click_text/type/select/scroll/highlight/wait/wait_for_user/site_search/await_*. 요소 매칭은 `resolveActionTarget` 다신호 스코어드 resolver 사용
- **다신호 스코어드 resolver** (`resolveActionTarget`): xpath / semantic locator / text 는 각각 후보 "수집" 신호일 뿐이고, 최종 선택은 descriptor 전체(role·accessible name·href·text·xpath 일치·visible)에 대한 점수로 한다. 의미 신호 0점인 xpath 단독 일치는 기각 (DOM 재배열 오클릭 방지), 이름이 살짝 바뀐 요소는 fuzzy 이름 매칭(정확/숫자무시/포함)으로 보정. 동점이면 특정 불가로 실패. locator 도 text 도 없는 legacy 액션만 xpath 단독 수용
- **heal write-back**: 보정 매칭으로 찾은 요소의 새 xpath/locator/text 를 결과에 `heal` 로 동봉 → background 가 `/dom/element/heal` 로 서버 저장본 갱신 (페이지 변경 적응)
- **hover 메뉴 대응**: resolver 가 고른 요소가 visible 목록에 없으면 `tryAncestorHover(el)` 로 조상 (≤5 hops, visible 이고 body 아님) 에 pointerover/pointerenter/mouseover/mouseenter dispatch + 180ms 대기 → 재추출. 여전히 hidden 이면 스코어 검증을 통과한 요소이므로 강제 시도
- `highlightElement(el, holdMs)` — 600ms 펄스 오버레이
- `persistentHighlight(el)` — rAF 추적, await_* 용 영구 펄스. cleanup 함수 반환
- `waitForUserClick(targetEl, timeoutMs)` — `{userClicked, timedOut}`. 대상의 자손/이벤트 경로(composedPath)/가까운 조상(≤3단계, 행 전체 클릭 메뉴) 클릭을 모두 대상 클릭으로 인정
- `waitForInput(el, suggestedValue, eventName, timeoutMs)` — user 직접 입력 OR "계속" 자동 채움
- `executeSiteSearch(query)` — `SEARCH_INPUT_SELECTORS` 후보 시도 + Enter

## `sidebar/sidebar.js`
DOM ready 후 module 패턴.

### 주요 영역
- Port 연결 (`bench-sidebar` 아님, 그냥 익스텐션 default)
- 메시지 렌더링 (assistant/action/wait/error/complete 버블). 과거 로그도 fallback·후보·graph·XPath 등 내부 표현을 숨겨 사용자용 문구로 표시
- 진행률 바, 입력창, 빠른 칩
- 헤더 버튼: 대화 내역, 세션 초기화, 설정
- 설정 패널: 엔드포인트 드랍다운 (`planning_endpoint` storage 키) + DB stats (read-only). DB reset 은 관리자 익스텐션 "DB" 탭으로 분리됨
- 대화 내역: `POST /conversations/sessions` → 리스트 → 클릭 시 메시지 로드

### chrome.storage.local 키
- `session_id`, `session_expires_at`
- `known_sessions: string[]`
- `planning_endpoint: "/plan" | "/plan/strict" | "/navigate"` (기본 `/plan`)
- (`server_url_override` 는 제거됨)
- (`exploration_mode` 는 제거됨)
