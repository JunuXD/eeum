# server/routers — 엔드포인트 명세

전부 FastAPI `APIRouter`. 모든 응답에 `processing_ms: int` + `tokens: TokenUsage` 포함 (스키마는 `models/schemas.py`). 변경 시 같이 갱신.

## `plan.py`
- `POST /plan` → `PlanResponse` — 자동 실행 + safety.apply 후처리. `llm.plan_actions` 사용
- `POST /plan/strict` → `PlanResponse` — 모든 click/click_text/type/select 를 `await_*` 로 wrap. `llm.plan_actions_strict` 사용
- 공통 헬퍼:
  - `_action_from_llm(a: dict, elements: list[DomElement]) -> NavigationStep | None` — LLM JSON → typed Pydantic. index 기반 액션은 elements[idx] 의 xpath 로 변환
  - `_run_plan(req, plan_fn) -> PlanResponse` — touch session → history (HISTORY_LIMIT=20) → plan_fn → safety.apply → 응답
  - `_defer_action(action)` — strict 모드의 await_* wrapping

## `query.py` (라우트는 `/navigate`)
- `POST /navigate` → `QueryResponse` — **LLM 결정자 기반 + page 단위 검색**. DB 는 page 단위 후보를 만들고 LLM (`query_llm.decide`) 이 최종 target + navigation_path + reasoning + resolution + notice 작성. LLM 실패 시 결정적 fallback (`_build_deterministic`).
  - **응답 직전 `safety.apply` 후처리** (LLM 경로·fallback 공통) — navigation_path 의 위험 click/type 을 highlight + wait_for_user 로 치환. 검사 풀 = current_elements + 선택된 target 후보의 저장 elements. 풀에 없는 미래 hop 은 ClickTextAction 의 text 검사가 커버
  - **도착 페이지 요소 컨텍스트**: 후보 payload 의 `elements` (인덱싱 시점 actionable 스냅샷) 를 top-2 후보에 한해 LLM 프롬프트에 노출 — 도착 페이지에서의 type/select/click 을 결정자가 미리 계획 가능 ("마지막 1마일")
  - 의도 계층: `intent.extract` → `site_rules.lookup_direct_service` (정확 매칭 시 override) → 검색 약하고 (best_score < 0.55) hint 없을 때 `official_site.lookup` (Wikidata)
  - Qdrant top-30 (1 state = 1 point) → 룰 boost re-rank → top-5 후보로 LLM 에 입력
  - re-rank boost (page-level 만): same_domain +0.15, same_state +0.10, path_keyword +0.05
  - top 1~2 후보에 대해 `graph.shortest_path` 미리 조회 → LLM 컨텍스트
  - `current_elements` 동봉되고 인덱스 cold 면 `page_summary.summarize` + `embedding.embed_one` + `upsert_state` 즉석 실행
  - 404: 후보도 fallback_url 도 없을 때만
  - `resolution`: `same_page` (nav_path=[]) / `graph_path` / `find_link` / `direct_navigate` / `official_lookup` / `needs_clarification` / `page_explain`
  - same_page 일 때 nav_path 는 빈 배열 → 클라이언트가 current_elements 에서 매칭
  - **intent 가 ambiguous=true 면** 검색·LLM 결정자 건너뛰고 `needs_clarification` 응답 즉시 반환 (notice = 사용자에게 다시 물을 한 줄)
  - **intent.extract 에 직전 2턴 대화 동봉**: `conversations.get_recent_messages(session_id, 5)` → user/assistant 만 필터 + 현재 query 와 동일한 trailing user 제거 → 최대 4 메시지 (2턴). 직전 봇 clarifying_question 에 대한 사용자 답이면 합쳐서 의도 명확화 (예: 직전 "주문 내역" + 봇 "어느 쇼핑몰?" + 현재 "쿠팡" → 검색 거치지 않고 ambiguous=false 로 흐름 진행). 합쳐도 모호하면 다시 needs_clarification
  - **intent.extract 에 현재 페이지 URL 도 같이 전달**: 사용자가 사이트를 명시 안 해도 현재 도메인으로 site_hint 추론 가능 (예: coupang.com 에 있을 때 "주문 내역" → site_hint="coupang.com" 자동 채움). 검색엔진 결과 페이지는 채택 안 함
  - **query 가 page-explain 패턴 (`_is_page_explain`)** 이면 intent.extract / 검색 / LLM 결정자 전부 건너뛰고 `page_summary.describe(current_url, current_elements)` 1회 호출 → `resolution="page_explain"`, `navigation_path=[]`, `notice=설명` 으로 즉시 반환. 지시 대명사 ("이 페이지/현재 페이지/이게/이거/여기" 등) + 동사 ("설명/뭐야/어떤 곳/요약" 등) 둘 다 매칭해야 발동. `describe` 는 임베딩 매칭용 `summarize` 와 분리된 사용자 노출 프롬프트 — "~하고 싶어"류 동어반복 방지. /plan 의 R0 룰과 의도 동일
- 핵심 함수:
  - `_build_from_llm(decision, candidates, ...)` — LLM JSON → QueryResponse. target_index 검증, 액션 Pydantic 파싱
  - `_build_deterministic(...)` — LLM 호출 실패 시 폴백. 룰 기반 target 선택 + nav path + auth notice
  - `_parse_action(raw) -> NavigationStep | None` — 액션 dict → typed Pydantic (환각 방지)
  - `_auth_notice_and_wait(meta, url) -> (notice, wait_for_user|None)`
- 헬퍼: `_registered_domain`, `_same_site`, `_hostname`, `_boost`, `_to_target`, `_find_link_to`

## `baseline.py`
- `POST /baseline` → `BaselineResponse` — 단일 LLM 호출 (RAG/그래프/safety 없음). `baseline.plan` 호출 + index→xpath 변환만

## `judge.py`
- `POST /judge` → `JudgeResponse` — `judge.judge` 호출. **judge_tokens** 필드로 토큰 격리 (시스템 metrics 와 분리)

## `dom.py` (prefix `/dom`)
- `POST /dom/check` → `DomCheckResponse` — Neo4j `State` 노드 존재 여부 → `cache_miss` bool
- `POST /dom/upload` → `DomUploadResponse` — `auth.detect` → `page_summary.summarize` (LLM 1회) → `embedding.embed_one` (페이지 임베딩 1회) → `vector_store.upsert_state` (actionable 요소 top-30 을 `element_ranker.select_actionable` 로 추려 payload `elements` 동봉) + Neo4j `upsert_state` + (referrer 있으면) `add_edge`. `stored` 는 항상 0 또는 1 (page 단위)

## `admin.py` (prefix `/admin`)
- `POST /admin/reset` → dict — Qdrant 컬렉션 드롭&재생성 + Neo4j 전체 DETACH DELETE. 세션/대화는 보존
- `GET /admin/stats` → dict — `{qdrant_points, neo4j_states, neo4j_edges}`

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
