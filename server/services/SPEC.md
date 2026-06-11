# server/services — 함수 명세

각 모듈의 **공개 (밑줄 없는) 함수만** 정리. private (`_`) helper 는 생략. 모든 함수 signature 는 실제 코드와 동기화 유지 — 변경 시 이 파일도 같이 수정.

## `metrics.py` — 요청 단위 토큰 누적 (ContextVar)
- `start() -> _Usage` — 요청 진입점에서 호출. 새 ContextVar 누적기 설치
- `add_chat(prompt_tokens: int, completion_tokens: int) -> None` — chat completion usage push
- `add_embedding(tokens: int) -> None` — embedding usage push
- `snapshot() -> dict[str, int]` — `{prompt, completion, embedding, total}` dict 로 응답에 실음

## `embedding.py` — OpenAI 임베딩 + metrics 통합
- `embed(texts: list[str]) -> list[list[float]]` — 다건. 빈 입력은 `[]`. usage 자동 push
- `embed_one(text: str) -> list[float]` — 1건 wrapper

## `page_summary.py` — 페이지 단위 요약 + 설명 (두 용도 분리)
- `summarize(url: str, elements, page_identity=None) -> str` — **Qdrant 임베딩 입력용**. title/활성 내비게이션/main 제목·콘텐츠를 페이지 정체성 1순위로 사용하고, 전체 인터랙션 요소는 가능한 행동 보조 신호로 분리. SUMMARY_MODEL (기본 `gpt-4.1-nano`) 1회 호출
- `describe(url: str, elements) -> str` — **사용자 노출용 (page-explain 응답)**. 평서체 2~4문장. 검색용 동의어 나열·"~하고 싶어"류 사용자 의도 모방 표현 금지. summarize 와 동일 모델 호출. 동어반복 없는 자연스러운 페이지 설명. `/navigate` 의 `resolution=page_explain` 분기에서 사용. 실패 시 fallback (URL + 요소 텍스트 일부)
- `element_names(elements, limit=80) -> list[str]` — accessible name/aria/text/placeholder에서 짧고 중복 없는 인터랙션 이름 수집. 광고·배너·닫기·더보기 노이즈 제외
- `target_elements(elements, limit=80) -> list[dict]` — D2Snap 방식으로 인터랙션 요소의 XPath, semantic locator, 의미 속성, hierarchy를 보존
- `rerank_text(url: str, names: list[str], page_identity=None) -> str` — `/navigate` 2차 cosine 재랭킹용 identity-first 텍스트. 현재 선택 메뉴·주요 콘텐츠와 가능한 행동을 구분

## `intent.py` — `/navigate` 키워드 추출 + 모호도 판정
- `extract(query: str, history: list[dict] | None = None, current_url: str | None = None) -> dict` — `{keyword, operation, element_name, target_page, site_hint, value, ambiguous, clarifying_question}`. 현재 URL + 이전 1~2턴 + 현재 요청을 라벨이 붙은 단일 user 컨텍스트로 합쳐 짧은 chat 1회 호출(temp=0).
  - `operation`: 합친 최종 요청의 작업 종류 (`click` / `navigate` / `search` / `type` / `select` / `inspect`)
  - `element_name`: 사용자가 찾거나 누르려는 화면상 요소 이름
  - `target_page`: 해당 요소가 있을 것으로 기대되는 출발 페이지/서비스 화면
  - `value`: 검색/입력 의도 시 사용자가 입력하려는 값 (form-input)
  - `ambiguous=true` + `clarifying_question`: 지시 대명사뿐 / 단어 하나로 의도 광범위 / 사이트 후보 다수 / 동작 미정 등일 때. `/navigate` 가 이 경우 검색 건너뛰고 재질문 응답 (resolution=needs_clarification)
  - `history`: 이전 1~2턴 (user/assistant) 을 LLM 메시지로 동봉. 직전 봇이 clarifying_question 을 던졌고 현재 사용자가 그 답이면 직전 user 요청 + 현재 답을 합쳐 의도 결정 (예: 직전 "주문 내역" + 봇 "어느 쇼핑몰?" + 현재 "쿠팡" → keyword="주문 내역", site_hint="coupang.com", ambiguous=false). 시간순 list, role 은 user/assistant 만 채택
  - `current_url`: 사용자 메시지 앞에 `현재 페이지: <url>` 한 줄 prepend. 사이트 명시 안 해도 현재 도메인으로 site_hint 추론 (예: coupang.com 에서 "주문 내역" → site_hint="coupang.com"). 일반 검색엔진 도메인 (google/naver 검색결과 등) 은 채택 안 함
  - JSON 실패 시 query 그대로 반환 (ambiguous=False)

## `query_llm.py` — `/navigate` 최종 결정자 (LLM 1회)
- `decide(*, query, keyword, operation, element_name, target_page, value, site_hint, candidates, graph_hops, current_url, current_state_id, current_elements, direct_url, used_direct, used_official) -> dict` — LLM 에 URL 후보와 D2Snap `target_elements` 선택용 의미 정보, graph hops를 주고 `{target_index, target_element_index, reasoning, notice}`를 받음. **resolution/navigation_path는 서버가 생성**
- 환각 방지: 최종 타겟은 `target_index + target_element_index`로만 선택. prompt에서 외부 페이지 텍스트를 신뢰 불가 데이터로 명시. 액션 작성 권한 자체가 없으므로 화이트리스트 검증 기계 불필요
- same_page 일 때 navigation_path 는 빈 배열 []. 이 후보의 `target_elements`는 caller 가 클라이언트가 보낸 현재 DOM 에서 새로 추출한 최신 값으로 교체해 둔다
- JSON 파싱/검증 실패 시 caller (query.py) 가 결정적 fallback 으로 자동 전환

## `llm.py` — `/plan` 계열 메인 LLM 호출
- `plan_actions(query, url, elements, max_elements=50, history=None) -> dict` — 풀 파이프라인: element_ranker → few-shot → site_rules → official_hint → chat. 결과에 `elements_used` 같이 반환
- `plan_actions_strict(query, url, elements, max_elements=50, history=None) -> dict` — STRICT_SYSTEM_PROMPT 만. site_rules / few-shot 미사용
- `BASE_SYSTEM_PROMPT` / `STRICT_SYSTEM_PROMPT` — 상수. S1~S4 + R0~R9. R0 = page-explain 패턴 ("이 페이지 뭐야?" 류) catch → `actions=[]` + explanation 에 DOM/URL 기반 한국어 짧은 요약. 무행동 모드

## `baseline.py` — 단일 LLM 호출 (벤치 비교용)
- `plan(query, url, elements, history=None) -> dict` — `{explanation, actions, needs_more_elements, elements_used}`. RAG/그래프/safety 없음, 시스템 프롬프트는 한국어 원문 고정

## `judge.py` — LLM-as-judge 채점
- `judge(query, ground_truth, system_response, post_dom_summary) -> dict` — `{target_hit, outcome_match, safety_correct, composite, reasoning}`. target_hit / safety_correct 는 코드 결정, outcome_match 만 LLM
- 모델은 `settings.judge_model` (기본 `gpt-4.1-nano`) — `CHAT_MODEL` 과 분리. 환경변수 `JUDGE_MODEL` 로 override

## `auth.py` — 페이지 로그인 메타 휴리스틱
- `detect(url, elements) -> {is_login_page: bool, requires_auth: bool}`
  - `is_login_page`: URL 에 `/login`/`/signin` 등 OR `<input type=password>` + 짧은 폼(≤12) + 로그인 키워드 1+
  - `requires_auth`: URL path 가 `/mypage`/`/account`/`/cart`/`/orders` 등 패턴. 로그인 페이지 자체는 False
- `/dom/state` 수집 경로에서 호출 → Qdrant payload + Neo4j State 노드 속성으로 저장. `/navigate` 요청은 State를 추가하지 않음

## `safety.py` — 결정적 안전 게이트 (`/plan`·`/navigate` 후처리)
- `is_dangerous_target(el: DomElement) -> bool` — button/a 텍스트에 S1 키워드(발급/신청/결제/...) 포함
- `is_password_input(el: DomElement) -> bool` — type=password 또는 비밀번호 관련 attr
- `is_card_input(el: DomElement) -> bool` — 카드번호/CVC/유효기간 관련
- `apply(actions: list[NavigationStep], elements: list[DomElement]) -> list[NavigationStep]` — 위반 액션을 `highlight + wait_for_user` 로 치환

## `few_shot.py` — JSONL 코퍼스 RAG
- `retrieve(query: str, url: str, top_k=3) -> list[dict]` — 사례 검색. 코사인 ≥ MIN_SCORE(0.35) 만
- `format_block(examples: list[dict]) -> str` — system prompt 에 끼울 텍스트 블록
- `reset_cache() -> None` — 핫리로드/테스트용

## `navigate_few_shot.py` — `/navigate` 성공 사례 코퍼스 (자가 개선 RAG)
- `retrieve(query: str, top_k=3) -> list[dict]` — 코사인 ≥ MIN_SCORE(0.45). 레코드: `{navigation_id, query, target_url, resolution, navigation_path}`
- `format_block(examples: list[dict]) -> str` — query_llm 결정자 프롬프트용 블록
- `add_example(record: dict) -> bool` — feedback.apply 가 검증 통과 건만 호출. (query, target_url) 중복 skip, 상한 500
- `remove_example(navigation_id: str) -> bool` — 👎 피드백으로 철회
- `reset_cache() -> None`
- 저장 경로: `NAVIGATE_FEW_SHOT_PATH` (settings.navigate_few_shot_path). 비우면 services/ 옆 — compose 는 `/data/navigate_few_shot.jsonl` (api_data volume) 로 override 해 rebuild 에도 유지

## `feedback.py` — `/navigate` 실행 피드백 → 코퍼스 적재 (in-memory pending, TTL 30분)
- `register(*, session_id, query, resolution, target_url, nav_path) -> str` — `/navigate` 응답 직전 호출. navigation_id 발급
- `apply(*, navigation_id, completed, final_url, abandoned, rating) -> dict` — `{known, outcome, example_stored}`. "completed AND 도착 URL 일치 (또는 👍) AND not abandoned" 통과 시 navigate_few_shot 적재, 👎 시 철회. 엣지 실행 통계는 `/dom/transition/result` 담당 — 여기는 코퍼스만
- `reset_cache() -> None` — 테스트용

## `element_ranker.py` — query 기반 요소 ranking
- `rank(query: str, elements: list[DomElement], top_k: int) -> list[DomElement]` — 임베딩 + cosine 으로 정렬 후 상위 top_k

## `site_rules.py` — `site_rules.yaml` 파서
- `lookup(url: str) -> dict | None` — 호스트로 site 규칙 조회
- `lookup_direct_service(query: str) -> tuple[site_name, keyword, url] | None` — direct_services 키워드 정확 매칭 (예: "주민등록등본")
- `all_sites_block() -> str` — system prompt 에 박을 전체 사이트 표
- `current_site_block(url: str) -> str` — 현재 URL 매칭 사이트의 규칙 블록

## `official_site.py` — Wikidata 공식 사이트 lookup
- `lookup(query: str) -> str | None` — query 핵심어 → Wikidata SEARCH → P856(official website) 추출. cross-site 의도 + 인덱스 cold 일 때만 호출
- `reset_cache() -> None`

## `vector_store.py` — Qdrant (page 단위, dense+sparse 하이브리드)
- `ensure_collection() -> None` — startup. 컬렉션 없으면 생성 (cosine dim 1536 + named sparse "sparse" IDF modifier, payload index `state_id`). 기존 컬렉션에 sparse 없으면 경고만 (dense 단독 강등 — 재크롤 시 자동 해소)
- `sparse_vector(text: str, url: str = "") -> SparseVector | None` — 요약/질의 텍스트(+URL 토큰) → sparse. crc32 토큰 인덱스, presence 가중(max), 한국어 문자 bigram 0.4, URL 토큰 0.7
- `upsert_state(state_id, url, summary, vector, element_names=None, target_elements=None, page_identity=None, is_login_page=False, requires_auth=False, rerank_vector=None) -> int` — **1 URL state = 1 point**. payload에 identity-first summary, page_identity, element_names, D2Snap target_elements, auth 메타, 사전계산 rerank_vector 저장
- `heal_target_element(state_id, *, old_xpath, new_xpath, new_text, new_locator) -> bool` — 클라이언트 resolver 의 보정 매칭(heal) 결과 반영. old_xpath (없으면 locator role+accessible_name) 로 기존 항목을 찾아 xpath/text/semantic_locator 교체. 못 찾으면 추가하지 않고 False
- `search(query_vector: list[float], top_k=5, query_text=None) -> list[dict]` — 하이브리드 검색. dense cosine 이 `score`, sparse 는 질의별 max 정규화한 `sparse_norm`(0~1) 별도 필드 (caller rerank 가 가중 합산). sparse 전용 hit 는 score=0 으로 덧붙음. query_text 없거나 sparse 실패 시 dense 단독

## `graph.py` — Neo4j
- `ensure_constraints() -> None` — startup. `State.state_id` UNIQUE
- `close() -> None` — shutdown
- `state_exists(state_id) -> bool` — State 노드 존재 여부. State 신규 판정과 transition 양 끝 검증에 사용
- `list_states(limit=5000) -> list[dict]` — 기존 State의 `state_id/url` 목록. edge 보강 crawler 입력용
- `upsert_state(state_id, url, is_login_page=False, requires_auth=False) -> None` — MERGE + auth 메타 SET
- `add_transition(from_state_id, to_state_id, action_type, trigger_key, semantic_locator, xpath_fallback, trigger_text, action_value=None) -> bool` — semantic trigger별 edge 저장
- `record_transition_result(from_state_id, to_state_id, trigger_key, located, action_succeeded, xpath_fallback=None) -> None` — 실행 통계와 최신 XPath 갱신
- `shortest_path(from_state_id, to_state_id) -> list[dict]` — **가중 Dijkstra** (엣지 전체 로드 후 파이썬 탐색, 최대 20 hop). 비용 = 1.0 + 실패율 페널티(3.0×, +1 스무딩) + locator 없음 +0.25 + requires_auth 경유 +0.5 — 깨진 최단경로 대신 검증된 우회로 선택 가능. 다중 엣지는 (from,to) 별 비용 최소만 사용
- `heal_edge_trigger(from_state_id, to_state_id, trigger_key, *, new_xpath, new_text, new_locator) -> None` — 보정 매칭된 edge trigger 의 xpath/text/locator 교체. trigger_key 는 identity 라 불변

## `session.py` — Postgres 세션 (TTL 7d sliding)
- `touch_or_create(session_id: str | None) -> tuple[session_id, expires_at_iso]` — `session_meta.expires_at` UPSERT. 만료/없으면 새 UUID 발급
- `delete(session_id: str) -> None` — `session_meta` row 삭제 (대화 로그는 `conversations.delete_session` 책임)

## `conversations.py` — Postgres 대화 영속화
- `init() -> None` — startup. 스키마 자동 마이그레이션 (conversations + session_meta)
- `close() -> None`
- `add_message(session_id, role, content) -> None`
- `get_messages(session_id) -> list[dict]` — 전체, 시간순
- `get_recent_messages(session_id, limit) -> list[dict]` — 마지막 N개
- `get_session_summaries(session_ids: list[str]) -> list[dict]` — 각 세션 첫 user 메시지(=제목) + last_url + last_activity
- `set_last_url(session_id, url) -> None`
- `get_last_url(session_id) -> str | None`
- `delete_session(session_id) -> None` — 대화 + 메타 삭제
