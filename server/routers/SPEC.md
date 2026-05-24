# server/routers — 엔드포인트 명세

전부 FastAPI `APIRouter`. 모든 응답에 `processing_ms: int` + `tokens: TokenUsage` 포함 (스키마는 `models/schemas.py`). 변경 시 같이 갱신.

## `plan.py`
- `POST /plan` → `PlanResponse` — 자동 실행 + safety.apply 후처리. `llm.plan_actions` 사용
- `POST /plan/strict` → `PlanResponse` — 모든 click/click_text/type/select 를 `await_*` 로 wrap. `llm.plan_actions_strict` 사용
- 공통 헬퍼:
  - `_action_from_llm(a: dict, elements: list[DomElement]) -> NavigationStep | None` — LLM JSON → typed Pydantic. index 기반 액션은 elements[idx] 의 xpath 로 변환
  - `_run_plan(req, plan_fn) -> PlanResponse` — touch session → history (HISTORY_LIMIT=20) → plan_fn → safety.apply → 응답
  - `_defer_action(action)` — strict 모드의 await_* wrapping

## `query.py`
- `POST /query` → `QueryResponse` — **LLM 결정자 기반**. DB 는 후보를 만들고 LLM (`query_llm.decide`) 이 최종 target + navigation_path + reasoning + resolution + notice 작성. LLM 실패 시 결정적 fallback (`_build_deterministic`).
  - 의도 계층: `intent.extract` → `site_rules.lookup_direct_service` (정확 매칭 시 override) → 검색 약하고 (best_score < 0.55) hint 없을 때 `official_site.lookup` (Wikidata)
  - Qdrant top-30 → 룰 boost re-rank → top-5 후보로 LLM 에 입력
  - re-rank boost: aria_match +0.30, tag_actionable +0.05, same_domain +0.15, same_state +0.10, path_keyword +0.05
  - top 1~2 후보에 대해 `graph.shortest_path` 미리 조회 → LLM 컨텍스트
  - `current_elements` 동봉되고 인덱스 cold 면 즉석 upsert (auth meta 포함)
  - 404: 후보도 fallback_url 도 없을 때만
  - `resolution`: `same_page` / `graph_path` / `find_link` / `direct_navigate` / `official_lookup` / `needs_clarification`
  - **intent 가 ambiguous=true 면** 검색·LLM 결정자 건너뛰고 `needs_clarification` 응답 즉시 반환 (notice = 사용자에게 다시 물을 한 줄)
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
- `POST /dom/upload` → `DomUploadResponse` — `auth.detect` → 요소 임베딩 → Qdrant upsert + Neo4j upsert_state (auth 메타 포함) + (referrer 있으면) add_edge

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
