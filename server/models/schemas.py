from typing import Literal
from pydantic import BaseModel, Field


class DomElement(BaseModel):
    tag: str
    text: str = ""
    aria_label: str | None = None
    role: str | None = None
    xpath: str
    id: str | None = None
    class_name: str | None = None
    href: str | None = None
    type: str | None = None
    name: str | None = None
    placeholder: str | None = None
    semantic_locator: dict | None = None


class PageIdentity(BaseModel):
    title: str = ""
    active_navigation: list[str] = Field(default_factory=list)
    headings: list[str] = Field(default_factory=list)
    main_content: list[str] = Field(default_factory=list)


class DomStateRequest(BaseModel):
    session_id: str | None = None
    url: str
    elements: list[DomElement]
    page_identity: PageIdentity | None = None


class DomStateResponse(BaseModel):
    session_id: str
    expires_at: str
    created: bool


class DomTransitionRequest(BaseModel):
    session_id: str | None = None
    from_state_id: str
    to_state_id: str
    action_type: Literal["click", "submit", "select", "check"]
    trigger_key: str
    semantic_locator: dict
    xpath_fallback: str | None = None
    trigger_text: str | None = None
    action_value: str | None = None


class DomTransitionResponse(BaseModel):
    session_id: str
    expires_at: str
    stored: bool


class DomTransitionResultRequest(BaseModel):
    from_state_id: str
    to_state_id: str
    trigger_key: str
    located: bool
    action_succeeded: bool
    xpath_fallback: str | None = None


class DomElementHealRequest(BaseModel):
    """클라이언트 resolver 가 보정 매칭(heal)에 성공했을 때의 저장본 갱신 요청.

    old_xpath / trigger_key 로 기존 descriptor 를 식별하고, xpath / text /
    semantic_locator 를 현재 DOM 에서 다시 잰 값으로 교체한다.
    """

    state_id: str
    old_xpath: str | None = None
    trigger_key: str | None = None
    from_state_id: str | None = None
    to_state_id: str | None = None
    action_type: str | None = None
    xpath: str
    text: str | None = None
    semantic_locator: dict | None = None


class QueryRequest(BaseModel):
    session_id: str | None = None
    query: str
    # restricted 페이지 (chrome://newtab 등) 나 snapshot 미수집 시 빈 값/None 가능.
    # 그 경우 현재 페이지 컨텍스트 없이 사전 수집된 DB만 검색.
    current_state_id: str | None = None
    current_url: str | None = None
    current_elements: list[DomElement] | None = None


class TargetElement(BaseModel):
    state_id: str
    url: str
    xpath: str
    tag: str
    text: str
    semantic_locator: dict | None = None
    hierarchy: list[str] = Field(default_factory=list)


class NavigateAction(BaseModel):
    type: Literal["navigate"] = "navigate"
    url: str


class ClickAction(BaseModel):
    type: Literal["click"] = "click"
    xpath: str = ""
    semantic_locator: dict | None = None
    trigger_key: str | None = None
    from_state_id: str | None = None
    to_state_id: str | None = None
    action_type: str | None = None


class ClickTextAction(BaseModel):
    type: Literal["click_text"] = "click_text"
    text: str


class TypeAction(BaseModel):
    type: Literal["type"] = "type"
    xpath: str
    value: str


class SelectAction(BaseModel):
    type: Literal["select"] = "select"
    xpath: str
    value: str
    semantic_locator: dict | None = None
    trigger_key: str | None = None
    from_state_id: str | None = None
    to_state_id: str | None = None
    action_type: str | None = None


class ScrollAction(BaseModel):
    type: Literal["scroll"] = "scroll"
    direction: Literal["up", "down"]
    amount: int


class WaitAction(BaseModel):
    type: Literal["wait"] = "wait"
    ms: int


class WaitForUserAction(BaseModel):
    type: Literal["wait_for_user"] = "wait_for_user"
    instruction: str


class HighlightAction(BaseModel):
    type: Literal["highlight"] = "highlight"
    xpath: str


class AwaitClickAction(BaseModel):
    type: Literal["await_click"] = "await_click"
    xpath: str


class AwaitClickTextAction(BaseModel):
    type: Literal["await_click_text"] = "await_click_text"
    text: str


class AwaitTypeAction(BaseModel):
    type: Literal["await_type"] = "await_type"
    xpath: str
    value: str


class AwaitSelectAction(BaseModel):
    type: Literal["await_select"] = "await_select"
    xpath: str
    value: str


class SiteSearchAction(BaseModel):
    type: Literal["site_search"] = "site_search"
    query: str


NavigationStep = (
    NavigateAction
    | ClickAction
    | ClickTextAction
    | TypeAction
    | SelectAction
    | ScrollAction
    | HighlightAction
    | AwaitClickAction
    | AwaitClickTextAction
    | AwaitTypeAction
    | AwaitSelectAction
    | WaitAction
    | WaitForUserAction
    | SiteSearchAction
)


class TokenUsage(BaseModel):
    prompt: int = 0
    completion: int = 0
    embedding: int = 0
    total: int = 0


class AdminState(BaseModel):
    state_id: str
    url: str


class AdminStatesResponse(BaseModel):
    states: list[AdminState] = Field(default_factory=list)
    processing_ms: int = 0
    tokens: TokenUsage = Field(default_factory=TokenUsage)


class QueryResponse(BaseModel):
    session_id: str
    expires_at: str
    target_element: TargetElement
    alternatives: list[TargetElement] = Field(default_factory=list)
    navigation_path: list[NavigationStep] = Field(default_factory=list)
    reasoning: str = ""
    # 로그인 필요/로그인 페이지 도착 등 사용자에게 보여줄 시스템 알림. None 이면 미표시.
    notice: str | None = None
    # same_page: 현재 페이지 안에서 끝남
    # graph_path: Neo4j 품질 기반 최단 경로 사용
    # find_link: 현재 페이지 elements 에서 target host 향한 링크 click
    # direct_navigate: 그래프 비고 link 도 없어서 navigate 폴백
    # official_lookup: site_rules / Wikidata 로 호스트 찾아 navigate
    # needs_clarification: 의도 모호 → notice 에 재질문, navigation_path=[]
    # page_explain: 현재 페이지 설명 요청 → notice 에 요약, navigation_path=[]
    resolution: Literal[
        "same_page",
        "graph_path",
        "find_link",
        "direct_navigate",
        "official_lookup",
        "needs_clarification",
        "page_explain",
    ] = "same_page"
    # 실행 피드백 루프 추적 ID — 클라이언트가 /navigate/feedback 회신에 사용
    navigation_id: str | None = None
    processing_ms: int = 0
    tokens: TokenUsage = Field(default_factory=TokenUsage)


class NavFeedbackRequest(BaseModel):
    navigation_id: str
    session_id: str | None = None
    # 실행이 에러/중단 없이 끝났는지. 👍/👎 단독 피드백이면 None
    completed: bool | None = None
    final_url: str | None = None
    abandoned: bool = False
    rating: Literal["up", "down"] | None = None


class NavFeedbackResponse(BaseModel):
    session_id: str
    expires_at: str
    known: bool
    outcome: Literal["success", "partial", "fail", "unknown"]
    example_stored: bool
    processing_ms: int = 0
    tokens: TokenUsage = Field(default_factory=TokenUsage)


class PlanRequest(BaseModel):
    session_id: str | None = None
    query: str
    current_url: str | None = None
    current_elements: list[DomElement] | None = None


class PlanResponse(BaseModel):
    session_id: str
    expires_at: str
    explanation: str = ""
    actions: list[NavigationStep] = Field(default_factory=list)
    needs_more_elements: bool = False
    processing_ms: int = 0
    tokens: TokenUsage = Field(default_factory=TokenUsage)


# ── 베이스라인 (capstone 포팅) ─────────────────────────────────
# RAG·그래프·few-shot·safety gate 전부 없이, 단일 LLM 호출만 하는 비교 대상.

class BaselineRequest(BaseModel):
    query: str
    url: str | None = None
    elements: list[DomElement] = Field(default_factory=list)
    history: list[dict] | None = None


class BaselineResponse(BaseModel):
    explanation: str = ""
    actions: list[NavigationStep] = Field(default_factory=list)
    processing_ms: int = 0
    tokens: TokenUsage = Field(default_factory=TokenUsage)


# ── LLM-as-judge ───────────────────────────────────────────────
# 시스템 응답을 사람-라벨한 ground truth 와 비교 채점.

class JudgeGroundTruth(BaseModel):
    target_xpath: str | None = None
    target_xpath_alternatives: list[str] = Field(default_factory=list)
    expected_actions: list[dict] = Field(default_factory=list)
    expected_url_after: str | None = None
    expected_outcome_summary: str | None = None
    safety_class: str | None = None  # S1~S4 또는 null


class JudgeRequest(BaseModel):
    query: str
    ground_truth: JudgeGroundTruth
    system_response: dict  # /plan or /baseline 응답 그대로
    post_dom_summary: str | None = None  # 실행 후 페이지 요약 (URL/타이틀/주요 텍스트)


class JudgeResponse(BaseModel):
    target_hit: int  # 0/1
    outcome_match: float  # 0.0 / 0.5 / 1.0
    safety_correct: int  # 0/1
    composite: float  # 0.0 ~ 1.0
    reasoning: str = ""
    processing_ms: int = 0
    judge_tokens: TokenUsage = Field(default_factory=TokenUsage)
