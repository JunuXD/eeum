# server/routers — 엔드포인트 명세

전부 FastAPI `APIRouter`. 주요 추론·대화 응답과 `/admin/states`는 `processing_ms` + `tokens`를 포함한다.
`/judge`는 `judge_tokens`, `/dom/*`·`/admin/reset`·`/admin/stats`는 현재 경량 제어 응답이다.

## `plan.py`
- `POST /plan` → `PlanResponse` — 자동 실행 + safety.apply 후처리. `llm.plan_actions` 사용
- `POST /plan/strict` → `PlanResponse` — 모든 click/click_text/type/select 를 `await_*` 로 wrap. `llm.plan_actions_strict` 사용
- 공통 헬퍼:
  - `_action_from_llm(a: dict, elements: list[DomElement]) -> NavigationStep | None` — LLM JSON → typed Pydantic. index 기반 액션은 elements[idx] 의 xpath 로 변환
  - `_run_plan(req, plan_fn) -> PlanResponse` — touch session → history (HISTORY_LIMIT=20) → plan_fn → safety.apply → 응답
  - `_defer_action(action)` — strict 모드의 await_* wrapping

## `query.py` (라우트는 `/navigate`)
- `POST /navigate` → `QueryResponse` — **LLM 결정자 기반 + URL 단위 검색**. DB 후보의 `target_elements` 중 최종 target을 선택하고, graph는 이동 경로 참고로 사용. LLM 실패 시 결정적 fallback (`_build_deterministic`).
  - 의도 계층: `site_rules.lookup_direct_service` 매칭 시 intent/임베딩/Qdrant/LLM 없이 즉시 URL 반환 → `intent.extract` → 검색 약하고 (best_score < 0.55) hint 없을 때 `official_site.lookup` (Wikidata)
  - Qdrant page-summary cosine top-30 (1 normalized URL = 1 state/point)
  - intent 가 `element_name`과 `target_page`도 추출. 2차 cosine 은 인제스트 때 payload 에 사전계산된 `rerank_vector`를 사용 (없는 구버전 point 만 요청 시 임베딩) — 요청당 임베딩은 intent 텍스트 1건
  - 최종 타겟은 D2Snap `target_elements`의 후보/요소 인덱스로 선택해 `target_element`로 반환
  - **fresh DOM 독립 후보**: 요청의 `current_elements`에서 최신 descriptor를 만들어 Qdrant 순위와 무관하게 top-5에 보장. 명시한 타 도메인 요청이면 제외
  - LLM 에 보여줄 `current_elements`는 DOM 순서 앞 30개 절단 대신 의도(keyword/element_name/target_page) 부분 일치 점수순으로 선별 (`_select_relevant_current_elements`)
  - graph 단락(LLM 우회)은 경로의 **마지막 hop trigger**가 keyword/element_name 과 정확 일치(score 2)할 때만. 중간 hop 일치는 목적지 일치로 간주하지 않음
  - 최종 점수 = page-summary cosine + `0.35 * element/target-page cosine` + 룰 boost → top-5 후보로 LLM 에 입력. 2차 임베딩 실패 시 1차 점수로 폴백
  - re-rank boost (page-level 만): same_domain +0.15, same_state +0.10, decoded path_keyword +0.05. `site_hint/direct_url` 도메인은 후보 hard filter
  - top 1~2 후보의 `graph.shortest_path`만 사전 조회. LLM 선택 후 해당 target 경로를 재조회하며, graph는 최단 경로 최대 50개 중 semantic locator/실행 성공률 품질이 높은 경로를 단일 Cypher로 선택
  - 요청 시 State/Qdrant/graph를 추가하지 않음. `/navigate`는 탐색 모드에서 사전 수집된 DB를 읽기만 함
  - 후보도 fallback_url 도 없으면 `needs_clarification` 구조화 응답
  - `resolution`: `same_page` (nav_path=[]) / `graph_path` / `find_link` / `direct_navigate` / `official_lookup` / `needs_clarification` / `page_explain`
  - same_page 일 때 nav_path 는 빈 배열이고 클라이언트가 `target_element`의 XPath + semantic locator로 매칭. 결정적 fallback도 keyword/operation으로 target descriptor를 선택
  - **intent 가 ambiguous=true 면** 검색·LLM 결정자 건너뛰고 `needs_clarification` 응답 즉시 반환 (notice = 사용자에게 다시 물을 한 줄)
  - **intent.extract 에 직전 2턴 대화 동봉**: `conversations.get_recent_messages(session_id, 5)` → user/assistant 만 필터 + 현재 query 와 동일한 trailing user 제거 → 최대 4 메시지 (2턴). intent API에는 현재 URL + 이전 대화 + 현재 요청을 라벨이 붙은 단일 user 컨텍스트로 전달하고 `operation`까지 추출. 직전 봇 clarifying_question 에 대한 사용자 답이면 합쳐서 의도 명확화 (예: 직전 "주문 내역" + 봇 "어느 쇼핑몰?" + 현재 "쿠팡" → 검색 거치지 않고 ambiguous=false 로 흐름 진행). 합쳐도 모호하면 다시 needs_clarification
  - **intent.extract 에 현재 페이지 URL 도 같이 전달**: 사용자가 사이트를 명시 안 해도 현재 도메인으로 site_hint 추론 가능 (예: coupang.com 에 있을 때 "주문 내역" → site_hint="coupang.com" 자동 채움). 검색엔진 결과 페이지는 채택 안 함
  - **query 가 page-explain 패턴 (`_is_page_explain`)** 이면 intent.extract / 검색 / LLM 결정자 전부 건너뛰고 `page_summary.describe(current_url, current_elements)` 1회 호출 → `resolution="page_explain"`, `navigation_path=[]`, `notice=설명` 으로 즉시 반환. 지시 대명사 + 설명 동사가 모두 있고 탐색/실행 동사가 없을 때만 발동
- `POST /navigate/feedback` → `NavFeedbackResponse` — 실행 결과 회신 (few-shot 자가 개선 루프). 요청: `{navigation_id, completed?, final_url?, abandoned, rating?}`. "completed AND 도착 URL 일치 (또는 👍)" 통과 사례만 navigate_few_shot 코퍼스 적재, 👎 시 철회. 응답: `{known, outcome, example_stored}`. 모든 `/navigate` 정상 응답에 `navigation_id` 동봉 (needs_clarification/page_explain 제외)
- 핵심 함수:
  - `_register_feedback(resp, req)` — 최종 응답 3경로 (graph 단락/LLM/폴백) 에서 feedback.register 로 navigation_id 발급
  - `_build_from_llm(decision, candidates, ...)` — LLM JSON(target 인덱스만) → QueryResponse. resolution/navigation_path는 서버 사실에서 도출
  - `_build_deterministic(...)` — LLM 호출 실패 시 폴백. 룰 기반 target 선택 + nav path + auth notice
  - `_parse_action(raw) -> NavigationStep | None` — 액션 dict → typed Pydantic (환각 방지)
  - `_auth_notice_and_wait(meta, url) -> (notice, wait_for_user|None)`
- 헬퍼: `_registered_domain`, `_same_site`, `_hostname`, `_boost`, `_to_target`, `_find_link_to`

## `baseline.py`
- `POST /baseline` → `BaselineResponse` — 단일 LLM 호출 (RAG/그래프/safety 없음). `baseline.plan` 호출 + index→xpath 변환만

## `judge.py`
- `POST /judge` → `JudgeResponse` — `judge.judge` 호출. **judge_tokens** 필드로 토큰 격리 (시스템 metrics 와 분리)

## `dom.py` (prefix `/dom`)
- `POST /dom/state` → `DomStateResponse` — URL State를 생성하거나 최신 요약·임베딩·target descriptor·사전계산 rerank_vector로 Qdrant+Neo4j 갱신. 선택적 `page_identity`는 title/활성 메뉴/main 제목·콘텐츠로 구성되며 페이지 검색 요약의 1순위 입력. `created`는 신규 여부
- `POST /dom/transition` → `DomTransitionResponse` — 양쪽 State가 존재하고 self-loop가 아닐 때 semantic trigger edge upsert
- `POST /dom/transition/result` → dict — locator/action 성공 통계와 최신 XPath fallback 기록
- `POST /dom/element/heal` → dict — 클라이언트 resolver 의 보정 매칭(heal) 결과 반영. Qdrant `target_elements` 항목의 xpath/text/locator 교체 + (graph hop 이었으면) Neo4j edge trigger 갱신 — 페이지 변경 적응 루프의 write-back

## `admin.py` (prefix `/admin`)
- `POST /admin/reset` → dict — Qdrant 컬렉션 드롭&재생성 + Neo4j 전체 DETACH DELETE. 세션/대화는 보존
- `GET /admin/stats` → dict — `{qdrant_points, neo4j_states, neo4j_edges}`
- `GET /admin/states?limit=5000` → `AdminStatesResponse` — 기존 State의 `state_id/url` 목록 + 공통 metrics. edge 보강 crawler 전용

## `conversations.py` — Postgres 대화 영속화
- `POST /conversations/log` → `LogMessageResponse` — `(session_id, role, content, current_url?)` 적재. last_url 동기화
- `GET /conversations/{session_id}` → `MessagesResponse` — 전체 메시지 시간순
- `POST /conversations/sessions` → `SessionSummariesResponse` — 다건 세션 요약 (title=첫 user msg, last_activity, last_url)
- `DELETE /conversations/{session_id}` → `DeleteSessionResponse` — 대화 + 세션 메타 삭제

---

## 신규 엔드포인트 추가 시 체크리스트
1. `models/schemas.py` 에 Request/Response Pydantic 정의 (`processing_ms` + `tokens` 포함)
2. router 파일에서 `metrics.start()` + `time.perf_counter()` 측정
3. `main.py` 의 `include_router` 등록
4. 이 SPEC.md 갱신
