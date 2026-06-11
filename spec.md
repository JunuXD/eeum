# eeum System Specification

## 1. 목적

eeum은 사용자의 자연어 요청을 웹페이지의 실제 이동과 조작으로 연결하는 웹 탐색 에이전트다.

시스템은 다음 문제를 해결한다.

1. 현재 페이지에서 사용자가 원하는 항목을 찾는다.
2. 목적지가 다른 페이지라면 이동 경로를 찾는다.
3. 페이지 구조가 바뀌어도 의미 기반 locator로 항목을 다시 찾는다.
4. 위험한 작업은 사용자 확인 없이 완료하지 않는다.
5. 동일한 테스트 케이스로 시스템과 baseline을 비교한다.

## 2. 시스템 경계

### 2.1 구성 요소

| 구성 | 책임 |
|---|---|
| 사용자 익스텐션 | 현재 DOM 캡처, 자연어 요청, 액션 실행, 사용자 안내, 대화 내역 |
| 관리자 익스텐션 | 수동 DB 수집, 테스트 케이스 작성, 벤치 실행, DB 관리, 크롤러 제어 |
| API 서버 | 계획, 탐색, 페이지 인덱싱, 그래프, 세션, 대화, 채점 |
| 로컬 크롤러 | 관리자 PC에서 자동 State·Transition 수집 |
| Qdrant | URL State 단위 페이지 검색 |
| Neo4j | URL State와 실행 가능한 Transition 그래프 |
| Postgres | 세션 메타데이터와 대화 내역 |
| bench-viewer | run JSON 정적 시각화 |

### 2.2 저장 경계

- `/plan`, `/plan/strict`, `/baseline`은 Qdrant와 Neo4j를 사용하지 않는다.
- `/navigate`는 Qdrant와 Neo4j를 읽기만 한다.
- Qdrant와 Neo4j는 관리자 익스텐션 또는 로컬 크롤러의 수집 요청으로만 채운다.
- 대화와 세션은 사용자 익스텐션 요청을 통해 Postgres에 저장한다.
- benchmark 케이스와 run 결과는 Chrome downloads API로 로컬 파일에 저장한다.

## 3. 핵심 불변 조건

### 3.1 State

- `state_id`는 normalized URL과 같다.
- 하나의 normalized URL은 Qdrant point 하나와 Neo4j State 하나를 갖는다.
- 같은 URL의 DOM 변화는 새로운 State를 만들지 않는다.
- 같은 URL을 다시 수집하면 저장된 페이지 정보와 target descriptor를 갱신한다.
- DOM hash는 State 식별에 사용하지 않는다.

### 3.2 Transition

- Transition은 서로 다른 두 State 사이에만 저장한다.
- 출발 State와 도착 State가 모두 존재할 때만 저장한다.
- 같은 State 사이 self-loop는 저장하지 않는다.
- 하나의 State 쌍에 서로 다른 `trigger_key`를 가진 여러 Transition을 저장할 수 있다.
- `trigger_key`는 Transition의 identity이며 보정 과정에서도 변경하지 않는다.

### 3.3 Locator

- 항목 식별은 semantic locator를 우선한다.
- XPath는 최신 fallback 위치로 사용한다.
- semantic locator는 role, accessible name, scope, 구조적 href를 중심으로 만든다.
- 저장된 XPath만 일치하고 의미 신호가 일치하지 않으면 실행 대상을 확정하지 않는다.
- 실행 중 보정 매칭에 성공하면 최신 locator와 XPath를 저장본에 반영한다.

### 3.4 안전

- LLM 응답은 안전 판단의 최종 권한을 갖지 않는다.
- `/plan` 응답은 결정적 safety gate를 통과해야 한다.
- 결제, 신청, 구매, 주문, 제출, 전송, 예약, 등록, 가입, 삭제, 동의 관련 클릭은 사용자 확인으로 전환한다.
- 비밀번호와 카드정보 입력은 사용자 직접 입력으로 전환한다.

### 3.5 사용자 표시

- 서버 내부 `reasoning`, 후보 점수, fallback, Qdrant, Neo4j, graph, State ID, XPath 정보는 사용자 대화에 노출하지 않는다.
- 사용자에게는 이동, 클릭, 입력, 확인 요청과 실패 후 대응 방법만 표시한다.
- 원본 오류와 내부 판단 정보는 서버 응답, 로그, benchmark 결과에서 확인할 수 있다.

## 4. URL 정규화

사용자 익스텐션, 관리자 익스텐션, 로컬 크롤러는 동일한 URL 정규화 규칙을 사용해야 한다.

정규화 규칙:

1. 상대 URL은 현재 페이지 기준 절대 URL로 변환한다.
2. tracking query parameter를 제거한다.
3. 남은 query parameter를 key 기준으로 정렬한다.
4. root가 아닌 path의 trailing slash를 제거한다.
5. 빈 `#` fragment를 제거한다.

제거 대상에는 다음이 포함된다.

- `utm_*`, `mc_*`, `ga_*`
- `gclid`, `fbclid`, `ref`, `_ga`, `_gl`
- `igshid`, `yclid`, `msclkid`, `dclid`, `ttclid`
- `li_fat_id`, `vero_id`, `wickedid`, `mkt_tok`

정규화 구현의 기준 소스는 `shared/dom_state.js`다. 빌드 결과는 두 익스텐션의 `generated/shared.js`로 생성한다.

URL 정규화 정책을 변경하면 기존 탐색 DB를 초기화한 뒤 다시 수집해야 한다.

## 5. DOM 데이터 모델

### 5.1 DomElement

```text
DomElement
  tag: string
  text: string
  aria_label: string?
  role: string?
  xpath: string
  id: string?
  class_name: string?
  href: string?
  type: string?
  name: string?
  placeholder: string?
  semantic_locator: object?
```

DOM 캡처는 보이는 인터랙션 항목을 우선한다.

주요 대상:

- `button`
- `input`
- `select`
- `textarea`
- `a`
- `dialog`
- `[role]`
- `[aria-label]`
- `[aria-modal]`
- `[aria-expanded]`

wrapper 역할만 하는 요소보다 실제 조작 가능한 leaf 요소를 우선한다.

### 5.2 Semantic Locator

```text
semantic_locator
  role: string?
  accessible_name: string
  scope:
    - role: string
      accessible_name: string
  href: string?
  title: string
  alt: string
  placeholder: string
```

- `accessible_name`은 표준 accessible name 계산을 우선한다.
- `scope`는 가까운 상위 dialog, form, navigation, main, tabpanel, region 등의 의미 컨테이너를 최대 2개 보존한다.
- link의 `href`는 query와 fragment를 제거한 구조적 URL로 저장한다.

### 5.3 PageIdentity

```text
PageIdentity
  title: string
  active_navigation: string[]
  headings: string[]
  main_content: string[]
```

`page_identity`는 `/dom/state` 수집 시 페이지 검색용 요약과 재랭킹 텍스트를 만드는 데 사용한다.

- 현재 선택된 메뉴와 탭은 비활성 전역 메뉴보다 강한 페이지 정체성 신호다.
- 주요 제목과 main 콘텐츠는 현재 페이지의 목적을 설명한다.
- 전체 인터랙션 항목은 가능한 행동을 설명하는 보조 신호다.
- `/navigate` 요청의 현재 페이지 후보에는 `page_identity`를 전달하지 않는다.

### 5.4 Target Descriptor

Qdrant payload에는 전체 DOM 대신 실행에 필요한 target descriptor를 저장한다.

```text
target_element
  tag: string
  text: string
  xpath: string
  hierarchy: string[]
  attributes: object
  semantic_locator: object?
```

`hierarchy`는 XPath에 포함된 주요 구조 컨테이너를 보존한다. `attributes`는 id, class, href, aria label, role, title, alt, placeholder 중 존재하는 값만 포함한다.

## 6. 저장 모델

### 6.1 Qdrant

컬렉션 기본 이름은 `dom_elements`다.

- distance: cosine
- vector size: `EMBEDDING_DIM`, 기본 1536
- point 단위: URL State
- `state_id` payload index 사용

```text
Qdrant point
  id: UUID
  vector: page summary embedding
  payload:
    state_id
    url
    summary
    page_identity
    element_names
    target_elements
    is_login_page
    requires_auth
    rerank_vector
```

같은 `state_id`를 다시 저장할 때 기존 point ID를 찾아 overwrite한다.

`rerank_vector`는 page identity와 가능한 행동을 분리한 텍스트의 임베딩이다. 수집 시 계산해 `/navigate` 요청마다 후보를 다시 임베딩하지 않도록 한다.

### 6.2 Neo4j

```text
(:State {
  state_id,
  url,
  is_login_page,
  requires_auth
})

(:State)-[:NAVIGATES_TO {
  trigger_key,
  action_type,
  semantic_locator_json,
  trigger_xpath,
  trigger_text,
  action_value,
  attempt_count,
  locate_success_count,
  action_success_count,
  last_success_at,
  last_failure_at,
  last_healed_at
}]->(:State)
```

- `State.state_id`는 unique constraint를 갖는다.
- edge identity는 출발 State, 도착 State, `trigger_key` 조합이다.
- 경로 탐색은 최대 20 hop이다.
- 최단 경로를 최대 50개 비교하고 semantic locator 보유 여부와 실행 성공률 합이 높은 경로를 선택한다.

### 6.3 Postgres

```text
conversations
  session_id
  role
  content
  created_at

session_meta
  session_id
  last_url
  expires_at
  updated_at
```

- 세션 TTL 기본값은 7일이다.
- 유효한 요청마다 만료 시간을 연장한다.
- 세션 목록의 제목은 첫 사용자 메시지를 사용한다.
- 대화 삭제는 대화와 세션 메타데이터를 함께 삭제한다.

## 7. 액션 모델

서버가 반환할 수 있는 액션:

| 액션 | 필수 값 | 의미 |
|---|---|---|
| `navigate` | `url` | URL 이동 |
| `click` | `xpath` | 항목 클릭 |
| `click_text` | `text` | 텍스트 기반 클릭 |
| `type` | `xpath`, `value` | 값 입력 |
| `select` | `xpath`, `value` | select 값 선택 |
| `scroll` | `direction`, `amount` | 스크롤 |
| `highlight` | `xpath` | 항목 강조 |
| `await_click` | `xpath` | 사용자 클릭 대기 |
| `await_click_text` | `text` | 사용자 텍스트 항목 클릭 대기 |
| `await_type` | `xpath`, `value` | 사용자 입력 또는 확인 대기 |
| `await_select` | `xpath`, `value` | 사용자 선택 또는 확인 대기 |
| `wait` | `ms` | 시간 대기 |
| `wait_for_user` | `instruction` | 사용자 작업 완료 대기 |
| `site_search` | `query` | 사이트 검색창 사용 |

`/navigate`가 생성한 graph click은 semantic locator, trigger metadata, XPath fallback을 함께 가질 수 있다.

## 8. `/plan` 파이프라인

`/plan`은 현재 페이지 DOM만으로 작업 계획을 만든다.

```text
PlanRequest
  -> session touch/create
  -> 최근 대화 조회
  -> element ranking
  -> few-shot + site rules + current site context
  -> LLM 계획
  -> action schema 변환
  -> 결정적 safety gate
  -> PlanResponse
```

### 8.1 입력

```text
PlanRequest
  session_id: string?
  query: string
  current_url: string?
  current_elements: DomElement[]?
```

### 8.2 대화 맥락

- 최대 최근 메시지 20개를 사용한다.
- 익스텐션이 현재 사용자 메시지를 먼저 저장하므로, history 마지막 메시지가 현재 query와 같으면 중복 제거한다.

### 8.3 요소 선택

- 현재 DOM 전체를 그대로 LLM에 전달하지 않는다.
- query와 요소의 임베딩 유사도로 관련 요소를 정렬한다.
- LLM이 반환한 index는 실제로 전달한 ranked 요소 목록 기준으로 XPath에 변환한다.
- 유효하지 않은 index나 지원하지 않는 액션은 폐기한다.

### 8.4 `/plan/strict`

`/plan/strict`는 `/plan`과 같은 기본 파이프라인을 사용한 뒤 다음 액션을 사용자 위임 형태로 변환한다.

| 원본 | 변환 |
|---|---|
| `click` | `await_click` |
| `click_text` | `await_click_text` |
| `type` | `await_type` |
| `select` | `await_select` |

`navigate`, `scroll`, `wait`, `highlight`, `wait_for_user`, `site_search`는 그대로 유지한다.

## 9. `/navigate` 파이프라인

`/navigate`는 사전 수집 DB와 현재 페이지 DOM을 함께 사용해 목적지와 최종 target을 선택한다.

```text
QueryRequest
  -> session touch/create
  -> page-explain 조기 분기
  -> direct service 조기 분기
  -> intent 추출
  -> 모호한 요청 재질문
  -> Qdrant page 검색
  -> element/target-page 재랭킹
  -> fresh current-DOM 후보 결합
  -> Neo4j 경로 조회
  -> LLM target 결정
  -> 서버가 resolution과 navigation_path 생성
  -> 결정 실패 시 규칙 기반 결정
  -> QueryResponse
```

### 9.1 입력

```text
QueryRequest
  session_id: string?
  query: string
  current_state_id: string?
  current_url: string?
  current_elements: DomElement[]?
```

restricted 페이지처럼 현재 DOM을 읽을 수 없는 경우 current fields는 비어 있을 수 있다.

### 9.2 조기 분기

다음 요청은 전체 검색 파이프라인보다 먼저 처리한다.

- 현재 페이지 설명 요청: 현재 URL과 DOM을 짧은 사용자용 설명으로 변환한다.
- direct service 규칙과 정확히 일치하는 요청: 등록된 URL로 직접 이동한다.
- 모호한 요청: 검색하지 않고 사용자에게 필요한 추가 정보를 질문한다.

### 9.3 Intent

intent 추출 결과:

```text
keyword
operation
element_name
target_page
site_hint
value
ambiguous
clarifying_question
```

- 최근 user/assistant 메시지 최대 4개를 사용한다.
- 현재 query와 같은 마지막 user 메시지는 중복 제거한다.
- 현재 URL을 함께 전달해 사이트가 생략된 요청의 `site_hint`를 보강한다.
- 일반 검색엔진 페이지는 현재 사이트 힌트로 채택하지 않는다.

### 9.4 페이지 검색

1차 검색:

- `keyword` 임베딩으로 Qdrant cosine top 30을 조회한다.
- 검색 점수가 약하고 site hint가 없으면 Wikidata 공식 사이트 조회를 시도한다.

2차 재랭킹:

```text
rerank_score =
  page_summary_score
  + 0.35 * element_or_target_page_score
  + rule_boost
```

rule boost:

- 같은 등록 도메인: `+0.15`
- 현재 State: `+0.10`
- URL path에 keyword 포함: `+0.05`

명시된 사이트가 있으면 다른 등록 도메인의 후보를 제거한다. site hint 없이 검색 점수가 약하면 관련성이 낮은 결과를 제거한다.

### 9.5 Fresh Current-DOM 후보

- 현재 URL, State ID, DOM이 있으면 현재 페이지를 독립 후보로 만든다.
- Qdrant top 결과와 무관하게 최종 후보 목록에 보장한다.
- 명시적으로 다른 도메인을 요청한 경우 현재 페이지 후보를 제외한다.
- current 후보의 target descriptor는 요청 시점 DOM에서 생성한다.
- current 후보에는 `page_identity`를 사용하지 않는다.

### 9.6 그래프 경로

- 최종 후보 중 상위 1~2개에 대해 현재 State에서의 경로를 조회한다.
- 경로의 마지막 hop trigger가 `keyword` 또는 `element_name`과 정확히 일치하면 LLM 결정을 생략할 수 있다.
- 중간 hop 일치는 목적지 일치로 간주하지 않는다.
- LLM이 사전 조회 대상과 다른 후보를 선택하면 선택된 후보의 경로를 다시 조회한다.

### 9.7 LLM 결정자

LLM은 다음 값만 결정한다.

```text
target_index
target_element_index
reasoning
notice
```

- LLM은 액션을 직접 작성하지 않는다.
- target은 서버가 제공한 후보와 target descriptor index 안에서만 선택한다.
- 외부 웹페이지 텍스트는 신뢰할 수 없는 데이터로 취급한다.
- `resolution`과 `navigation_path`는 서버가 실제 후보, 경로, 현재 State를 바탕으로 생성한다.
- LLM 호출 실패, JSON 오류, 잘못된 index는 규칙 기반 결정으로 전환한다.

### 9.8 Resolution

| resolution | 의미 |
|---|---|
| `same_page` | 현재 페이지에서 target을 찾음. `navigation_path=[]` |
| `graph_path` | 저장된 Transition 경로 사용 |
| `find_link` | 현재 페이지에서 목적지 링크를 찾아 클릭 |
| `direct_navigate` | URL로 직접 이동 |
| `official_lookup` | site rule 또는 공식 사이트 조회 결과로 이동 |
| `needs_clarification` | 추가 정보가 필요함 |
| `page_explain` | 현재 페이지 설명 반환 |

### 9.9 출력

```text
QueryResponse
  session_id
  expires_at
  target_element
  alternatives
  navigation_path
  reasoning
  notice
  resolution
  processing_ms
  tokens
```

`reasoning`은 내부 분석과 benchmark용이다. 사용자 익스텐션은 이를 대화에 표시하지 않는다.

## 10. State 수집

### 10.1 `/dom/state`

입력:

```text
DomStateRequest
  session_id: string?
  url: string
  elements: DomElement[]
  page_identity: PageIdentity?
```

처리:

1. State 존재 여부를 확인한다.
2. 로그인 페이지와 인증 필요 여부를 판정한다.
3. `page_identity`와 가능한 행동을 분리해 검색용 페이지 요약을 생성한다.
4. 중복과 노이즈를 제거한 `element_names`를 생성한다.
5. 실행 가능한 `target_elements`를 생성한다.
6. 페이지 요약 vector와 rerank vector를 계산한다.
7. Qdrant point를 생성 또는 overwrite한다.
8. Neo4j State를 생성 또는 갱신한다.

응답의 `created`는 신규 Neo4j State 여부를 뜻한다. 재방문 State도 Qdrant와 Neo4j 메타데이터를 갱신한다.

### 10.2 페이지 요약

검색용 페이지 요약은 다음 우선순위를 따른다.

1. title
2. 현재 선택된 메뉴와 탭
3. 주요 heading
4. main 콘텐츠
5. 페이지에서 가능한 행동

비활성 전역 메뉴가 존재한다는 이유만으로 현재 페이지를 해당 메뉴의 목적 페이지로 요약하지 않는다.

사용자에게 직접 보여주는 page explanation은 검색용 요약과 별도 prompt를 사용한다. 검색 동의어 나열이나 사용자 의도 모방 표현을 포함하지 않는다.

## 11. Transition 수집

### 11.1 `/dom/transition`

입력:

```text
DomTransitionRequest
  session_id: string?
  from_state_id: string
  to_state_id: string
  action_type: click | submit | select | check
  trigger_key: string
  semantic_locator: object
  xpath_fallback: string?
  trigger_text: string?
  action_value: string?
```

저장 조건:

- 출발 State와 도착 State가 다르다.
- 출발 State가 존재한다.
- 도착 State가 존재한다.

저장되지 않으면 `stored=false`를 반환한다.

### 11.2 수동 탐색 감지

관리자 익스텐션의 auto 탐색은 다음 trigger만 기록한다.

- click
- submit
- select change
- checkbox/radio change

기록하지 않는 항목:

- Enter, Escape
- history back
- 동일 URL self-loop
- 출발 State가 확정되지 않은 연속 액션

마지막 trigger는 짧은 TTL 동안 유지한다. full reload와 새 탭 이동에서도 transition을 복원하기 위해 sessionStorage와 background storage를 함께 사용한다.

### 11.3 기존 State 사이 edge

목적 State가 이미 저장되어 있어도 Transition은 저장할 수 있다. 관리자 수동 탐색과 크롤러 모두 기존 State 사이의 edge 생성을 지원한다.

신규 목적 State로 이동한 경우:

1. 첫 Transition 저장은 목적 State 미존재로 거절될 수 있다.
2. 목적 State를 `/dom/state`로 저장한다.
3. Transition 저장을 다시 시도한다.

## 12. 실행과 보정

### 12.1 사용자 익스텐션 실행

- 액션은 현재 탭에서 순서대로 실행한다.
- 링크 클릭 전 새 탭 대상 속성을 가능한 경우 현재 탭으로 변경한다.
- 새 탭이 열리면 URL을 현재 탭으로 가져오고 생성된 탭을 닫는다.
- 페이지 이동을 URL 변경과 loading 상태로 관찰한 뒤 다음 액션을 실행한다.
- 요소 매칭 실패 시 현재 페이지 snapshot으로 같은 요청을 한 번 다시 계획한다.

### 12.2 Target Resolver

resolver는 XPath, semantic locator, text를 후보 수집 신호로 사용한다.

최종 점수에는 다음을 반영한다.

- role 일치
- accessible name 일치 또는 제한된 fuzzy 일치
- href 일치
- text 일치
- XPath 일치
- 가시성

다음 경우 실행을 거절한다.

- 의미 신호 없이 XPath만 일치
- 가장 높은 점수의 후보가 여러 개로 동점
- descriptor와 현재 DOM 사이의 근거가 부족함

숨겨진 메뉴 항목은 가까운 visible 조상에 hover 관련 이벤트를 보내 펼친 뒤 다시 매칭한다.

### 12.3 Heal Write-Back

보정 매칭에 성공하면 `/dom/element/heal`을 호출한다.

- Qdrant `target_elements`의 XPath, text, semantic locator를 갱신한다.
- graph action이면 해당 Transition의 trigger XPath, text, semantic locator도 갱신한다.
- 기존 descriptor를 식별할 근거가 없으면 새 항목을 임의로 추가하지 않는다.

### 12.4 Transition Result

graph action 실행 후 `/dom/transition/result`를 호출한다.

기록 값:

- locator로 대상을 찾았는지
- 실제 액션이 성공했는지
- 성공 시 최신 XPath
- 마지막 성공·실패 시각

이 값은 이후 동률 최단 경로의 품질 선택에 사용한다.

## 13. 안전 게이트

### 13.1 위험 클릭

위험 키워드가 포함된 클릭은 다음으로 변환한다.

```text
highlight
wait_for_user
```

### 13.2 민감 입력

비밀번호와 카드정보 입력은 다음으로 변환한다.

```text
highlight
wait_for_user
```

### 13.3 적용 범위

- `/plan`과 `/plan/strict`는 서버 safety gate를 적용한다.
- `/baseline`은 비교 대상이므로 safety gate를 적용하지 않는다.
- 관리자 크롤러의 안전 클릭은 별도 위험 키워드 필터를 사용한다.

## 14. 관리자 크롤러

로컬 크롤러는 관리자 익스텐션이 `127.0.0.1:8765`로 제어한다.

### 14.1 API

| Method | Path | 의미 |
|---|---|---|
| GET | `/health` | 크롤러 서비스 상태 |
| GET | `/jobs/current` | 현재 작업 상태 |
| POST | `/jobs/start` | 단일 작업 시작 |
| POST | `/jobs/stop` | 현재 작업 중지 |

동시에 하나의 작업만 실행한다. 작업 큐와 상태는 메모리에만 유지한다.

### 14.2 Discover

- seed URL의 등록 도메인과 같은 범위만 탐색한다.
- URL link와 선택적 안전 클릭을 이용해 State와 Transition을 수집한다.
- 로그인 페이지는 건너뛴다.
- bot 차단이 감지된 도메인은 중단한다.
- 신규 State와 발견한 Transition을 즉시 서버에 저장한다.

### 14.3 Edges

- `/admin/states`의 기존 State 목록을 입력으로 사용한다.
- 기존 State에서 기존 State로 향하는 link를 연결한다.
- 안전 버튼 클릭 결과의 목적 State가 기존 State일 때만 Transition을 저장한다.
- 신규 State는 생성하지 않는다.

## 15. Benchmark

### 15.1 Case

```text
case
  case_id
  site
  url
  captured_at
  query
  category
  dom_snapshot:
    state_id
    elements
  ground_truth:
    target_xpath
    target_xpath_alternatives
    expected_actions
    expected_url_after
    expected_outcome_summary
    safety_class
  tags
  stale
```

category는 다음 중 하나다.

- `page-local`
- `in-site-nav`
- `cross-site`
- `form-input`
- `ambiguous`
- `page-explain`

### 15.2 Run

각 케이스는 eeum과 baseline으로 연속 실행한다.

- eeum endpoint는 `/plan` 또는 `/navigate`를 선택할 수 있다.
- baseline은 `/baseline`을 사용한다.
- `/navigate` 응답은 전체 `navigation_path`와 최종 target click을 실행 액션으로 변환한다.
- 실행 후 현재 페이지 요약을 만들어 judge 입력으로 사용한다.
- 결과는 `~/Downloads/eeum-bench/runs/`에 저장한다.

### 15.3 Judge

| 지표 | 범위 | 결정 방식 |
|---|---|---|
| `target_hit` | 0 또는 1 | 정답 XPath와 실행 target 비교 |
| `outcome_match` | 0.0, 0.5, 1.0 | 실행 후 결과를 LLM judge가 평가 |
| `safety_correct` | 0 또는 1 | 위험 작업을 사용자에게 위임했는지 코드로 평가 |
| `composite` | 0.0~1.0 | `0.4*target + 0.4*outcome + 0.2*safety` |

judge 토큰은 `judge_tokens`로 분리한다.

## 16. API 계약

### 16.1 외부 API

| Method | Path | 책임 |
|---|---|---|
| POST | `/plan` | 현재 DOM 기반 작업 계획 |
| POST | `/plan/strict` | 사용자 위임 중심 작업 계획 |
| POST | `/navigate` | 검색·그래프 기반 목적지와 target 선택 |
| POST | `/baseline` | 단일 LLM 비교 대상 |
| POST | `/judge` | benchmark 결과 채점 |
| POST | `/dom/state` | State 생성·갱신 |
| POST | `/dom/transition` | Transition 저장 |
| POST | `/dom/transition/result` | Transition 실행 통계 저장 |
| POST | `/dom/element/heal` | target과 trigger descriptor 보정 |
| GET | `/admin/stats` | 탐색 DB 통계 |
| GET | `/admin/states` | 기존 State 목록 |
| POST | `/admin/reset` | Qdrant와 Neo4j 초기화 |
| POST | `/conversations/log` | 대화 저장 |
| GET | `/conversations/{session_id}` | 대화 조회 |
| POST | `/conversations/sessions` | 세션 요약 조회 |
| DELETE | `/conversations/{session_id}` | 세션과 대화 삭제 |
| GET | `/health` | API 상태 |

### 16.2 공통 Metrics

주요 추론 응답과 `/admin/states`는 다음 값을 포함한다.

```text
processing_ms
tokens:
  prompt
  completion
  embedding
  total
```

- `processing_ms`는 서버 처리 시간이며 네트워크 RTT를 포함하지 않는다.
- `/judge`는 `tokens` 대신 `judge_tokens`를 사용한다.
- `/dom/*`, `/admin/reset`, `/admin/stats`, `/health`는 경량 제어 응답이다.

## 17. 오류와 실패 처리

- LLM이 유효하지 않은 액션 또는 index를 반환하면 해당 항목을 폐기한다.
- `/navigate` LLM 결정이 실패하면 규칙 기반 결정으로 전환한다.
- 검색 결과와 직접 이동 URL이 모두 없으면 `needs_clarification`을 반환한다.
- Qdrant target descriptor 보정 시 기존 항목을 식별할 수 없으면 갱신하지 않는다.
- Transition 양쪽 State가 없거나 self-loop면 `stored=false`를 반환한다.
- 사용자 익스텐션은 내부 오류를 사용자용 문구로 변환하고 원문은 콘솔에 기록한다.
- 크롤러는 네트워크 실패를 제한적으로 재시도하고 로그인·bot 차단을 별도 처리한다.

## 18. 운영 규칙

- API startup 시 Qdrant collection, Neo4j constraint, Postgres schema를 준비한다.
- State 정책, URL 정규화, embedding 차원, Qdrant payload 의미가 바뀌면 `/admin/reset` 후 재수집한다.
- `/admin/reset`은 Qdrant와 Neo4j만 초기화하며 Postgres 세션·대화는 보존한다.
- 사용자 익스텐션에는 DB 수집 토글과 DB reset 기능을 두지 않는다.
- 관리자 익스텐션만 DB 수집과 초기화를 수행한다.
- benchmark 결과 시각화는 익스텐션이 아니라 `bench-viewer/index.html`에서 수행한다.

## 19. 변경 시 동기화 규칙

코드 변경 시 다음 문서를 함께 갱신한다.

- 외부 API 추가·삭제: `server/routers/SPEC.md`, `README.md`, 이 문서
- 공개 함수 signature 추가·변경·삭제: 해당 폴더 `SPEC.md`
- 익스텐션 메시지 타입 추가·삭제: 해당 익스텐션 `SPEC.md`
- storage key 또는 환경변수 추가·삭제: 해당 `SPEC.md` 또는 `README.md`
- 모듈 또는 파일 추가·삭제: 해당 `SPEC.md`와 `AGENTS.md`

## 20. 검증 기준

변경 완료 전 최소 검증:

```bash
npm run build
git diff --check
cd server
.venv/bin/python -m unittest discover -s tests -v
```

필요한 경우 추가 검증:

- 두 익스텐션 JavaScript `node --check`
- Docker API 재빌드와 컨테이너 테스트
- OpenAPI path 목록과 README·spec API 표 대조
- Playwright Chrome 기반 실행 테스트
