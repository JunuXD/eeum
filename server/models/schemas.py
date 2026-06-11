from typing import Literal
from pydantic import BaseModel, Field


class DomElement(BaseModel):
    tag: str
    text: str = ""
    aria_label: str | None = None
    role: str | None = None
    xpath: str
    id: str | None = None
    href: str | None = None
    type: str | None = None
    name: str | None = None
    placeholder: str | None = None


class DomCheckRequest(BaseModel):
    session_id: str | None = None
    state_id: str
    url: str
    dom_hash: str


class DomCheckResponse(BaseModel):
    session_id: str
    expires_at: str
    cache_miss: bool


class DomUploadRequest(BaseModel):
    session_id: str | None = None
    state_id: str
    url: str
    dom_hash: str
    referrer_state_id: str | None = None
    trigger_xpath: str | None = None
    elements: list[DomElement]
    # 페이지 제목/헤딩(h1~h3)/활성 메뉴 텍스트. dom_hash 와 무관(state_id 호환 유지),
    # 요약 LLM 입력에만 사용해 "이 페이지가 무엇인지"(전입신고/IT섹션 등) 식별력↑.
    page_text: str | None = None


class DomUploadResponse(BaseModel):
    session_id: str
    expires_at: str
    stored: int


class QueryRequest(BaseModel):
    session_id: str | None = None
    query: str
    # restricted 페이지 (chrome://newtab 등) 나 snapshot 미수집 시 빈 값/None 가능.
    # 그 경우 cold-start 인덱싱과 same-page 우선 로직은 자동 skip.
    current_state_id: str | None = None
    current_url: str | None = None
    current_dom_hash: str | None = None
    current_elements: list[DomElement] | None = None


class TargetElement(BaseModel):
    state_id: str
    url: str
    xpath: str
    tag: str
    text: str


class NavigateAction(BaseModel):
    type: Literal["navigate"] = "navigate"
    url: str


class ClickAction(BaseModel):
    type: Literal["click"] = "click"
    xpath: str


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
    # graph_path: Neo4j shortestPath 사용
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
    # 실행 피드백 (POST /navigate/feedback) 상관키. needs_clarification/page_explain
    # 처럼 실행할 게 없는 응답은 None.
    navigation_id: str | None = None
    processing_ms: int = 0
    tokens: TokenUsage = Field(default_factory=TokenUsage)


class NavFeedbackStep(BaseModel):
    # index 는 /navigate 응답 navigation_path 의 0-based 위치. 클라이언트가 뒤에
    # 덧붙인 최종 클릭 등 범위 밖 인덱스는 서버가 무시.
    index: int
    status: Literal["ok", "fail", "skipped"]


class NavFeedbackRequest(BaseModel):
    navigation_id: str
    session_id: str | None = None
    # 실행 피드백: steps + final_url (+ abandoned). 👍/👎 단독 피드백: rating 만.
    steps: list[NavFeedbackStep] = Field(default_factory=list)
    final_url: str | None = None
    # await_click 류에서 사용자가 강조된 요소를 클릭하지 않고 떠남 — 경로 고장이
    # 아니라 사용자 선택이므로 엣지 fail 로 치지 않고 코퍼스 적재만 막는다.
    abandoned: bool = False
    rating: Literal["up", "down"] | None = None


class NavFeedbackResponse(BaseModel):
    session_id: str
    expires_at: str
    # known=False: navigation_id 가 만료/미발급 — 무시됨
    known: bool
    outcome: Literal["success", "fail", "partial", "unknown"]
    edges_recorded: int = 0
    example_stored: bool = False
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
