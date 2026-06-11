"""POST /navigate — DB 가 page 단위 후보를 만들고 LLM 이 최종 결정.

흐름:
  1. 세션 슬라이딩
  2. page-explain / site_rules.lookup_direct_service 매칭이면 즉시 반환
  3. intent.extract → {keyword, element_name, target_page, site_hint, value, ambiguous, clarifying_question}
  4. 모호하면 clarifying_question 반환 / 필요 시 official_site.lookup
  5. Qdrant page-summary cosine top-30
  6. top-30의 element names와 intent target_page/element_name cosine + 룰 boost → top-5 후보
  7. 현재 DOM 독립 후보 보장 + top 1~2 후보 graph.shortest_path 조회
  8. query_llm.decide(...) → target_index + target_element_index
  9. 서버가 navigation_path 생성. 실패 시 결정적 fallback.

설계 변경 (element → page 임베딩 후):
  - 후보가 page (state) 단위. payload 에 summary + 노이즈 억제 element_names 저장
  - element별 Qdrant point는 만들지 않고, 1차 top-30에 대해서만 element names 배치 임베딩
  - boost 룰은 same_state / same_domain / path_keyword, semantic 2차 점수는 별도 합산
"""
from __future__ import annotations

import logging
import math
import ipaddress
import re
import time
from urllib.parse import unquote, urlparse

from fastapi import APIRouter
from pydantic import ValidationError
import tldextract

from models.schemas import (
    ClickAction,
    ClickTextAction,
    NavFeedbackRequest,
    NavFeedbackResponse,
    NavigateAction,
    NavigationStep,
    QueryRequest,
    QueryResponse,
    SelectAction,
    TargetElement,
    TokenUsage,
    TypeAction,
    WaitForUserAction,
)
from services import (
    auth,
    conversations,
    embedding,
    feedback,
    graph,
    intent,
    metrics,
    navigate_few_shot,
    official_site,
    page_summary,
    query_llm,
    safety,
    session,
    site_rules,
    vector_store,
)


def _register_feedback(resp: QueryResponse, req: QueryRequest) -> QueryResponse:
    """응답 마무리 — safety 게이트 + 실행 피드백 루프 등록.

    safety 는 /plan 과 동일한 결정적 게이트. 클라이언트가 클릭을 await_* 로
    위임하긴 하지만, 서버 응답 자체가 위험 액션(결제/발급 click, 비밀번호 type)
    을 포함하지 않도록 한 번 더 보장 (벤치 러너 등 자동 실행 클라이언트 방어).
    """
    resp.navigation_path = safety.apply(
        resp.navigation_path, req.current_elements or []
    )
    resp.navigation_id = feedback.register(
        session_id=resp.session_id,
        query=req.query,
        resolution=resp.resolution,
        target_url=resp.target_element.url,
        nav_path=resp.navigation_path,
    )
    return resp


# intent.extract 에 동봉할 직전 대화 턴 수 (user+assistant pair 2개 = 4 메시지).
# 너무 많이 넣으면 토큰 비용 + 모호한 흐름이 멀리 떨어진 맥락에 끌려갈 수 있어 2턴만.
# 클라이언트가 plan 호출 직전에 user 메시지를 conversations 에 log 하므로 현재 query 와
# 같은 마지막 user 메시지가 history 에 이미 들어있을 가능성이 큼 — +1 더 받아서 trim.
_INTENT_HISTORY_TURNS = 2
_INTENT_HISTORY_LIMIT = _INTENT_HISTORY_TURNS * 2 + 1


_log = logging.getLogger("eeum.query")

_INPUT_TAGS = {"input", "textarea"}
_SELECT_TAGS = {"select"}
_WEAK_HIT_THRESHOLD = 0.55
_TOP_K_LLM = 5  # LLM 에 보여줄 후보 수
_ELEMENT_RERANK_WEIGHT = 0.35
# 하이브리드 sparse 점수 (질의별 max 정규화 0~1) 가중 — 정확 토큰 일치로
# 요약이 거의 같은 형제 문서(정부24 지적도/토지대장 등)를 가른다
_SPARSE_RERANK_WEIGHT = 0.20
_TLD_EXTRACT = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None)

# page-explain 트리거 — query 가 "이 페이지/현재 페이지/여기/이게" 류의 지시 대명사 AND
# "설명/뭐야/어떤 페이지/요약" 류의 동사·명사 둘 다 포함하면 매칭.
# 단독 "이" 는 한국어 일반 단어(이메일/이름)에 포함되므로 명시적 결합형만 허용.
_PAGE_EXPLAIN_DEICTICS_RE = re.compile(
    r"(?:^|\s)(?:이\s*페이지|이\s*사이트|이\s*화면|이게|이거|현재\s*페이지|현재\s*화면|여기|지금\s*페이지)(?:은|는|이|가|를)?(?=\s|$|[?.!,])"
)
_PAGE_EXPLAIN_VERBS_RE = re.compile(
    r"(설명|뭐\s*야|뭐\s*하|어떤\s*(?:곳|페이지|사이트)|무슨\s*(?:곳|페이지|사이트)|용도|개요|요약)"
)
_PAGE_EXPLAIN_ACTION_RE = re.compile(
    r"(찾아|눌러|클릭|이동|열어|결제|구매|주문|신청|로그인|검색)"
)
_CONTEXTUAL_PAGE_EXPLAIN_RE = re.compile(r"(소개|설명|개요|요약)")


def _is_page_explain(query: str) -> bool:
    if not query:
        return False
    q = query.strip()
    return (
        bool(_PAGE_EXPLAIN_DEICTICS_RE.search(q))
        and bool(_PAGE_EXPLAIN_VERBS_RE.search(q))
        and not bool(_PAGE_EXPLAIN_ACTION_RE.search(q))
    )


def _is_contextual_page_explain(
    query: str,
    operation: str | None,
    site_hint: str | None,
    current_url: str | None,
) -> bool:
    """Recognize "도서관 소개" style requests tied to the current site."""
    if (
        operation != "inspect"
        or not site_hint
        or not current_url
        or _PAGE_EXPLAIN_ACTION_RE.search(query)
        or not _CONTEXTUAL_PAGE_EXPLAIN_RE.search(query)
    ):
        return False
    hinted_url = site_hint if "://" in site_hint else f"http://{site_hint}"
    return _same_site(hinted_url, current_url)


def _registered_domain(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return ""
    if not host:
        return ""
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    extracted = _TLD_EXTRACT(host)
    return extracted.registered_domain or host


def _same_site(url_a: str, url_b: str) -> bool:
    da = _registered_domain(url_a)
    db = _registered_domain(url_b)
    return bool(da) and da == db


def _hostname(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except Exception:
        return ""


router = APIRouter(tags=["navigate"])


# 결정적 URL/state boost. element 의미 점수는 _element_rerank_scores 에서 별도 계산.
_BOOSTS = {
    "same_domain": 0.15,
    "same_state": 0.10,
    "path_keyword": 0.05,
}


def _boost(hit: dict, keyword: str, current_state_id: str, target_domain: str) -> float:
    extra = 0.0
    kw_l = (keyword or "").lower()
    if target_domain and _registered_domain(hit.get("url", "")) == target_domain:
        extra += _BOOSTS["same_domain"]
    if hit.get("state_id") == current_state_id:
        extra += _BOOSTS["same_state"]
    if kw_l:
        path = unquote(urlparse(hit.get("url", "")).path or "").lower()
        if kw_l in path:
            extra += _BOOSTS["path_keyword"]
    return extra


def _relevant_ranked_candidates(
    ranked: list[dict],
    *,
    target_domain: str,
    weak_unscoped_search: bool,
) -> list[dict]:
    if target_domain:
        return [
            hit
            for hit in ranked
            if _registered_domain(hit.get("url", "")) == target_domain
        ]
    if weak_unscoped_search:
        return []
    return ranked


def _select_relevant_current_elements(
    elements,
    *,
    keyword: str,
    element_name: str | None,
    target_page: str | None,
    limit: int = 30,
):
    """LLM 컨텍스트용 현재 페이지 요소 선별.

    DOM 순서 앞 N개 절단은 요소 많은 페이지에서 정작 대상 요소를 잘라낸다 —
    임베딩 추가 호출 없이 의도 텍스트 부분 일치로 점수화해 관련 요소를 앞세우고,
    남는 자리는 DOM 순서대로 채운다.
    """
    if not elements or len(elements) <= limit:
        return elements
    terms: set[str] = set()
    for phrase in (keyword, element_name, target_page):
        if not phrase or not isinstance(phrase, str):
            continue
        cleaned = phrase.strip().casefold()
        if not cleaned:
            continue
        terms.add(cleaned)
        terms.update(t for t in cleaned.split() if len(t) >= 2)
    scored = []
    for order, el in enumerate(elements):
        locator = getattr(el, "semantic_locator", None) or {}
        haystack = " ".join(
            str(part)
            for part in (
                getattr(el, "text", None),
                getattr(el, "aria_label", None),
                getattr(el, "href", None),
                getattr(el, "placeholder", None),
                locator.get("accessible_name"),
            )
            if part
        ).casefold()
        score = sum(1 for t in terms if t in haystack) if haystack else 0
        scored.append((score, order, el))
    relevant = sorted(
        (s for s in scored if s[0] > 0), key=lambda x: (-x[0], x[1])
    )
    rest = [s for s in scored if s[0] == 0]
    return [el for _, _, el in (relevant + rest)[:limit]]


def _text_match_score(text: str, terms: set[str]) -> int:
    value = (text or "").casefold()
    return sum(1 for term in terms if term and term in value)


def _intent_terms(
    keyword: str, element_name: str | None, target_page: str | None
) -> set[str]:
    terms: set[str] = set()
    for phrase in (keyword, element_name, target_page):
        if not isinstance(phrase, str):
            continue
        cleaned = phrase.strip().casefold()
        if not cleaned:
            continue
        terms.add(cleaned)
        terms.update(term for term in cleaned.split() if len(term) >= 2)
    return terms


def _current_dom_candidate(
    *,
    current_state_id: str,
    current_url: str | None,
    current_elements,
    keyword: str,
    element_name: str | None,
    target_page: str | None,
) -> dict | None:
    if not current_state_id or not current_url or not current_elements:
        return None
    names = page_summary.element_names(current_elements)
    targets = page_summary.target_elements(current_elements)
    terms = _intent_terms(keyword, element_name, target_page)
    lexical = max(
        [_text_match_score(name, terms) for name in names]
        + [_text_match_score(current_url, terms), 0]
    )
    return {
        "state_id": current_state_id,
        "url": current_url,
        "summary": "현재 페이지의 최신 DOM",
        "element_names": names,
        "target_elements": targets,
        "score": 0.0,
        "element_score": float(lexical > 0),
        "rerank_score": 0.10 + min(lexical, 3) * 0.20,
        "is_current_dom": True,
    }


def _with_current_candidate(
    ranked: list[dict],
    current_candidate: dict | None,
    *,
    target_domain: str,
) -> list[dict]:
    if current_candidate is None:
        return ranked[:_TOP_K_LLM]
    if (
        target_domain
        and _registered_domain(current_candidate.get("url", "")) != target_domain
    ):
        return ranked[:_TOP_K_LLM]
    others = [
        hit
        for hit in ranked
        if hit.get("state_id") != current_candidate.get("state_id")
    ]
    return (others[: _TOP_K_LLM - 1] + [current_candidate])[:_TOP_K_LLM]


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if not norm_a or not norm_b:
        return 0.0
    return dot / (norm_a * norm_b)


async def _element_rerank_scores(
    hits: list[dict],
    *,
    keyword: str,
    element_name: str | None,
    target_page: str | None,
    site_hint: str | None,
) -> dict[str, float]:
    """Second-stage cosine over first-stage candidates' interactive names.

    후보 측 rerank 벡터는 인제스트 때 사전계산해 payload(rerank_vector)에 있다 —
    여기서는 intent 텍스트와 (사전계산이 없는 구버전 point만) 임베딩한다.
    """
    intent_parts = [
        f"대상 페이지: {target_page}" if target_page else "",
        f"대상 홈페이지: {site_hint}" if site_hint else "",
        f"대상 요소 이름: {element_name or keyword}" if (element_name or keyword) else "",
    ]
    intent_text = "\n".join(part for part in intent_parts if part)
    candidates = [
        hit for hit in hits
        if isinstance(hit.get("element_names"), list) and hit["element_names"]
    ]
    if not intent_text or not candidates:
        return {}
    missing = [
        hit for hit in candidates
        if not (isinstance(hit.get("rerank_vector"), list) and hit["rerank_vector"])
    ]
    texts = [intent_text] + [
        page_summary.rerank_text(hit.get("url", ""), hit["element_names"])
        for hit in missing
    ]
    try:
        vectors = await embedding.embed(texts)
    except Exception as err:
        _log.warning("element rerank embedding failed (%s) — use first-stage scores", err)
        return {}
    if len(vectors) != len(texts):
        return {}
    query_vector = vectors[0]
    fresh = list(vectors[1:])
    scores: dict[str, float] = {}
    for hit in candidates:
        cached = hit.get("rerank_vector")
        vector = cached if isinstance(cached, list) and cached else fresh.pop(0)
        scores[hit["state_id"]] = max(0.0, _cosine(query_vector, vector))
    return scores


def _to_target(hit: dict, element_index: int | None = None) -> TargetElement:
    descriptor = None
    targets = hit.get("target_elements") or []
    if isinstance(element_index, int) and 0 <= element_index < len(targets):
        descriptor = targets[element_index]
    descriptor = descriptor if isinstance(descriptor, dict) else {}
    return TargetElement(
        state_id=hit.get("state_id") or "",
        url=hit.get("url") or "",
        xpath=descriptor.get("xpath") or "",
        tag=descriptor.get("tag") or "",
        text=descriptor.get("text") or "",
        semantic_locator=descriptor.get("semantic_locator"),
        hierarchy=descriptor.get("hierarchy") or [],
    )


def _best_target_element_index(
    hit: dict,
    *,
    keyword: str,
    element_name: str | None,
    operation: str | None,
) -> int:
    targets = hit.get("target_elements") or []
    if not targets:
        return -1
    terms = _intent_terms(keyword, element_name, None)
    best_index = -1
    best_score = 0
    for index, target in enumerate(targets):
        locator = target.get("semantic_locator") or {}
        attrs = target.get("attributes") or {}
        haystack = " ".join(
            str(value)
            for value in (
                target.get("text"),
                locator.get("accessible_name"),
                attrs.get("aria_label"),
                attrs.get("placeholder"),
                attrs.get("role"),
            )
            if value
        )
        score = _text_match_score(haystack, terms)
        tag = target.get("tag")
        if operation in {"type", "search"} and tag in _INPUT_TAGS:
            score += 2
        if operation == "select" and tag in _SELECT_TAGS:
            score += 2
        if score > best_score:
            best_index = index
            best_score = score
    return best_index


def _find_link_to(target_url: str, elements) -> dict | None:
    if not elements:
        return None
    t_host = _hostname(target_url)
    if not t_host:
        return None
    t_path = (urlparse(target_url).path or "").rstrip("/")
    for el in elements:
        href = getattr(el, "href", None)
        if not href:
            continue
        try:
            hu = urlparse(href)
        except Exception:
            continue
        if (hu.hostname or "").lower() != t_host:
            continue
        hp = (hu.path or "").rstrip("/")
        if hp == t_path:
            return el
    return None


def _graph_navigation_raw(graph_hops: list[dict]) -> list[dict]:
    """Build trusted actions directly from persisted graph edges."""
    actions: list[dict] = []
    for hop in graph_hops:
        if not _same_site(hop.get("from_url", ""), hop.get("to_url", "")):
            actions.append({"type": "navigate", "url": hop.get("to_url")})
        elif hop.get("action_type") == "select" and hop.get("action_value"):
            actions.append({
                "type": "select",
                "xpath": hop.get("trigger_xpath") or "",
                "value": hop["action_value"],
                "semantic_locator": hop.get("semantic_locator"),
                "trigger_key": hop.get("trigger_key"),
                "from_state_id": hop.get("from_state_id"),
                "to_state_id": hop.get("to_state_id"),
                "action_type": hop.get("action_type"),
            })
        elif hop.get("semantic_locator"):
            actions.append({
                "type": "click",
                "xpath": hop.get("trigger_xpath") or "",
                "semantic_locator": hop.get("semantic_locator"),
                "trigger_key": hop.get("trigger_key"),
                "from_state_id": hop.get("from_state_id"),
                "to_state_id": hop.get("to_state_id"),
                "action_type": hop.get("action_type"),
            })
        elif hop.get("trigger_text"):
            actions.append({"type": "click_text", "text": hop["trigger_text"]})
        elif hop.get("trigger_xpath"):
            actions.append({
                "type": "click",
                "xpath": hop["trigger_xpath"],
                "trigger_key": hop.get("trigger_key"),
                "from_state_id": hop.get("from_state_id"),
                "to_state_id": hop.get("to_state_id"),
                "action_type": hop.get("action_type"),
            })
        else:
            actions.append({"type": "navigate", "url": hop.get("to_url")})
    return actions


def _graph_path_intent_score(
    graph_hops: list[dict],
    *,
    keyword: str,
    element_name: str | None,
) -> int:
    """Score the final hop only: 2 exact, 1 partial, 0 unrelated."""
    needles = {
        value.strip().casefold()
        for value in (keyword, element_name)
        if isinstance(value, str) and value.strip()
    }
    score = 0
    if not graph_hops:
        return score
    hop = graph_hops[-1]
    locator = hop.get("semantic_locator") or {}
    values = (
        hop.get("trigger_text"),
        locator.get("accessible_name") if isinstance(locator, dict) else None,
    )
    for value in values:
        if not isinstance(value, str) or not value.strip():
            continue
        candidate = value.strip().casefold()
        for needle in needles:
            if candidate == needle:
                score = max(score, 2)
            elif len(needle) >= 2 and len(candidate) >= 2 and (
                needle in candidate or candidate in needle
            ):
                score = max(score, 1)
    return score


@router.post("/navigate", response_model=QueryResponse)
async def navigate(req: QueryRequest) -> QueryResponse:
    metrics.start()
    t0 = time.perf_counter()

    session_id, expires_at = await session.touch_or_create(req.session_id)
    current_state_id = req.current_state_id or ""

    # ── 0) page-explain 패턴 조기 분기 ─────────────────────────
    # /plan 의 R0 와 동일 의도. /navigate 는 intent.extract → 검색 → LLM 결정자 흐름이라
    # 시스템 프롬프트 룰이 안 닿으므로 여기서 정규식으로 catch. 현재 페이지 elements 가
    # 있을 때만 의미가 있으므로 그 경우에만 발동.
    if (
        _is_page_explain(req.query)
        and req.current_url
        and req.current_elements
    ):
        # describe 는 사용자 노출용 평서체. summarize (임베딩 매칭용 — "~하고 싶어" 등
        # 검색 친화 표현 포함) 와 분리되어 있어야 동어반복이 안 생긴다.
        description = await page_summary.describe(req.current_url, req.current_elements)
        return QueryResponse(
            session_id=session_id,
            expires_at=expires_at,
            target_element=TargetElement(
                state_id=current_state_id,
                url=req.current_url,
                xpath="",
                tag="",
                text="",
            ),
            alternatives=[],
            navigation_path=[],
            reasoning="현재 페이지 설명 요청 — 페이지 설명 반환 (page_explain).",
            resolution="page_explain",
            notice=description,
            processing_ms=int((time.perf_counter() - t0) * 1000),
            tokens=TokenUsage(**metrics.snapshot()),
        )

    direct = site_rules.lookup_direct_service(req.query)
    if direct:
        _, direct_kw, direct_url = direct
        return _build_deterministic(
            candidates=[],
            graph_hops=[],
            current_state_id=current_state_id,
            current_url=req.current_url or "",
            current_elements=req.current_elements or [],
            operation="navigate",
            value=None,
            keyword=direct_kw,
            direct_url=direct_url,
            used_official=False,
            used_direct=True,
            session_id=session_id,
            expires_at=expires_at,
            t0=t0,
        )

    # ── 1) 의도 ───────────────────────────────────────────
    # 직전 2턴(user+assistant 4 메시지)을 같이 넣어 맥락 해석.
    # 시나리오: 직전 봇이 clarifying_question 을 던졌고 (예: "어느 쇼핑몰?"),
    # 현재 사용자가 그 답("쿠팡")을 보낸 경우 — intent.extract 가 직전 user 요청
    # ("주문 내역") 과 현재 답을 합쳐 keyword="주문 내역" + site_hint="coupang.com" 으로
    # 명확화. 직전 사용자 요청이 그대로 history 마지막 user 로 들어가지만 현재 query
    # 와 동일하면 중복 제거.
    history_raw = await conversations.get_recent_messages(
        session_id, _INTENT_HISTORY_LIMIT
    )
    intent_history = [
        m for m in history_raw if m.get("role") in ("user", "assistant")
    ]
    # 마지막 user 메시지가 현재 query 와 동일하면 (재요청) drop — LLM 이 stutter 안 하도록
    if (
        intent_history
        and intent_history[-1].get("role") == "user"
        and (intent_history[-1].get("content") or "").strip() == req.query.strip()
    ):
        intent_history = intent_history[:-1]
    # 2턴(4 메시지)으로 캡 — 그 이상은 의도 해석 노이즈
    if len(intent_history) > _INTENT_HISTORY_TURNS * 2:
        intent_history = intent_history[-_INTENT_HISTORY_TURNS * 2 :]
    # current_url 도 같이 — 사용자가 사이트 명시 안 해도 현재 페이지 도메인으로 site_hint 추론
    parsed = await intent.extract(
        req.query, history=intent_history, current_url=req.current_url
    )
    keyword: str = parsed["keyword"]
    operation: str | None = parsed.get("operation")
    element_name: str | None = parsed.get("element_name")
    target_page: str | None = parsed.get("target_page")
    site_hint: str | None = parsed.get("site_hint")
    value: str | None = parsed.get("value")
    ambiguous: bool = bool(parsed.get("ambiguous"))
    clarifying: str | None = parsed.get("clarifying_question")

    if (
        _is_contextual_page_explain(
            req.query, operation, site_hint, req.current_url
        )
        and req.current_elements
    ):
        description = await page_summary.describe(req.current_url or "", req.current_elements)
        return QueryResponse(
            session_id=session_id,
            expires_at=expires_at,
            target_element=TargetElement(
                state_id=current_state_id,
                url=req.current_url or "",
                xpath="",
                tag="",
                text="",
            ),
            alternatives=[],
            navigation_path=[],
            reasoning="현재 사이트 소개 요청 — 페이지 설명 반환 (page_explain).",
            resolution="page_explain",
            notice=description,
            processing_ms=int((time.perf_counter() - t0) * 1000),
            tokens=TokenUsage(**metrics.snapshot()),
        )

    # ── 2-A) 의도가 모호하면 검색/LLM 결정자 건너뛰고 사용자에게 재질문
    if ambiguous and clarifying:
        return QueryResponse(
            session_id=session_id,
            expires_at=expires_at,
            target_element=TargetElement(state_id="", url="", xpath="", tag="", text=""),
            alternatives=[],
            navigation_path=[],
            reasoning="요청이 모호해서 추가 정보가 필요합니다.",
            resolution="needs_clarification",
            notice=clarifying,
            processing_ms=int((time.perf_counter() - t0) * 1000),
            tokens=TokenUsage(**metrics.snapshot()),
        )

    used_direct = False
    used_official = False
    direct_url: str | None = None

    target_domain = (
        _registered_domain(direct_url) if direct_url
        else (_registered_domain(f"http://{site_hint}") if site_hint else "")
    )

    # ── 3) 임베딩 검색 (page 단위, dense + sparse 하이브리드)
    query_vector = await embedding.embed_one(keyword)
    raw_hits = await vector_store.search(query_vector, top_k=30, query_text=keyword)
    best_score = float(raw_hits[0].get("score") or 0.0) if raw_hits else 0.0

    # 검색 약함 + hint 없음 → Wikidata 보강.
    # 단, sparse 정확 토큰 매칭이 강하면 (인덱스에 그 주제 페이지가 실재) dense 가
    # 약해도 Wikidata 를 안 탄다 — 짧은 고유어 질의(지적도 등)는 dense 가 원래 낮음.
    strong_sparse = any(
        float(h.get("sparse_norm") or 0.0) >= 0.7 for h in raw_hits[:10]
    )
    if (
        not site_hint and not direct_url
        and best_score < _WEAK_HIT_THRESHOLD and not strong_sparse
    ):
        url = await official_site.lookup(req.query)
        if url:
            direct_url = url
            site_hint = _hostname(url)
            target_domain = _registered_domain(url)
            used_official = True

    # ── 4) 1차 후보의 element names + 대상 페이지 cosine, 룰 boost re-rank → top-5
    element_scores = await _element_rerank_scores(
        raw_hits,
        keyword=keyword,
        element_name=element_name,
        target_page=target_page,
        site_hint=site_hint,
    )
    ranked = []
    for h in raw_hits:
        s = float(h.get("score") or 0.0)
        element_score = element_scores.get(h.get("state_id", ""), 0.0)
        ranked.append({
            **h,
            "element_score": element_score,
            "rerank_score": (
                s
                + _ELEMENT_RERANK_WEIGHT * element_score
                + _SPARSE_RERANK_WEIGHT * float(h.get("sparse_norm") or 0.0)
                + _boost(h, keyword, current_state_id, target_domain)
            ),
        })
    ranked.sort(key=lambda x: x["rerank_score"], reverse=True)

    weak_unscoped_search = (
        best_score < _WEAK_HIT_THRESHOLD
        and not site_hint
        and not direct_url
        and not strong_sparse
    )
    ranked = _relevant_ranked_candidates(
        ranked,
        target_domain=target_domain,
        weak_unscoped_search=weak_unscoped_search,
    )
    current_candidate = _current_dom_candidate(
        current_state_id=current_state_id,
        current_url=req.current_url,
        current_elements=req.current_elements or [],
        keyword=keyword,
        element_name=element_name,
        target_page=target_page,
    )
    candidates = _with_current_candidate(
        ranked, current_candidate, target_domain=target_domain
    )

    # 후보도 fallback_url 도 없으면 대화형 재질문
    if not candidates and not direct_url:
        return QueryResponse(
            session_id=session_id,
            expires_at=expires_at,
            target_element=TargetElement(state_id="", url="", xpath="", tag="", text=""),
            alternatives=[],
            navigation_path=[],
            reasoning="검색 가능한 페이지 후보를 찾지 못했습니다.",
            resolution="needs_clarification",
            notice="대상 사이트나 찾으려는 메뉴 이름을 더 구체적으로 알려주세요.",
            processing_ms=int((time.perf_counter() - t0) * 1000),
            tokens=TokenUsage(**metrics.snapshot()),
        )

    # ── 5) graph hops 미리
    graph_hops: list[dict] = []
    graph_target_index: int | None = None
    graph_intent_score = 0
    if current_state_id and candidates:
        first_path: tuple[int, list[dict]] | None = None
        for candidate_index, cand in enumerate(candidates[:2]):
            if cand["state_id"] == current_state_id:
                continue
            hops = await graph.shortest_path(current_state_id, cand["state_id"])
            if not hops:
                continue
            if first_path is None:
                first_path = (candidate_index, hops)
            intent_score = _graph_path_intent_score(
                hops,
                keyword=keyword,
                element_name=element_name,
            )
            if intent_score > graph_intent_score:
                graph_hops = hops
                graph_target_index = candidate_index
                graph_intent_score = intent_score
        if not graph_hops and first_path is not None:
            graph_target_index, graph_hops = first_path

    # 저장된 경로의 마지막 edge trigger가 요청 대상과 **정확히** 일치할 때만 LLM 을 우회한다.
    # 부분 일치(score 1)는 hop 선택에만 쓰고 결정은 LLM 에 넘긴다 — 짧은 keyword 가
    # 무관한 trigger text 에 substring 매칭돼 잘못된 경로로 직행하는 것을 방지.
    if graph_intent_score >= 2 and graph_target_index is not None:
        return _register_feedback(_build_from_llm(
            decision={
                "target_index": graph_target_index,
                "target_element_index": -1,
                "reasoning": "요청 대상과 일치하는 저장된 그래프 경로를 사용합니다.",
                "resolution": "graph_path",
                "notice": None,
            },
            candidates=candidates,
            graph_hops=graph_hops,
            current_state_id=current_state_id,
            current_elements=req.current_elements or [],
            direct_url=direct_url,
            used_official=used_official,
            session_id=session_id,
            expires_at=expires_at,
            t0=t0,
        ), req)

    # ── 6) LLM 결정자 호출
    # 피드백 루프가 검증한 과거 성공 사례 — 동일 유형 질의의 결정 참고용
    fs_examples = await navigate_few_shot.retrieve(req.query)
    try:
        decision = await query_llm.decide(
            query=req.query,
            keyword=keyword,
            operation=operation,
            element_name=element_name,
            target_page=target_page,
            value=value,
            site_hint=site_hint,
            candidates=candidates,
            graph_hops=graph_hops,
            current_url=req.current_url,
            current_state_id=current_state_id or None,
            current_elements=_select_relevant_current_elements(
                req.current_elements or [],
                keyword=keyword,
                element_name=element_name,
                target_page=target_page,
            ),
            direct_url=direct_url,
            used_direct=used_direct,
            used_official=used_official,
            few_shot_block=(
                navigate_few_shot.format_block(fs_examples) if fs_examples else None
            ),
        )
    except Exception as err:  # network/timeout/JSON decode
        _log.warning("query_llm call failed (%s) — fallback to deterministic", err)
    else:
        try:
            decision_hops = await _hops_for_decision(
                decision, candidates, current_state_id, graph_hops
            )
            return _register_feedback(_build_from_llm(
                decision=decision,
                candidates=candidates,
                graph_hops=decision_hops,
                current_state_id=current_state_id,
                current_elements=req.current_elements or [],
                direct_url=direct_url,
                used_official=used_official,
                session_id=session_id,
                expires_at=expires_at,
                t0=t0,
            ), req)
        except (ValidationError, KeyError, ValueError, IndexError) as err:
            _log.warning("query_llm decision rejected (%s) — fallback to deterministic", err)

    # ── 7) Fallback: 결정적 로직
    return _register_feedback(_build_deterministic(
        candidates=candidates,
        graph_hops=graph_hops,
        current_state_id=current_state_id,
        current_url=req.current_url or "",
        current_elements=req.current_elements or [],
        operation=operation,
        value=value,
        keyword=keyword,
        direct_url=direct_url,
        used_official=used_official,
        used_direct=used_direct,
        session_id=session_id,
        expires_at=expires_at,
        t0=t0,
    ), req)


@router.post("/navigate/feedback", response_model=NavFeedbackResponse)
async def navigate_feedback(req: NavFeedbackRequest) -> NavFeedbackResponse:
    """실행 결과 회신 — 검증 통과 사례를 few-shot 코퍼스에 적재 (👎 시 철회).

    엣지 실행 통계는 /dom/transition/result 가 담당 — 여기는 코퍼스 관리만.
    """
    metrics.start()
    t0 = time.perf_counter()
    session_id, expires_at = await session.touch_or_create(req.session_id)
    result = feedback.apply(
        navigation_id=req.navigation_id,
        completed=req.completed,
        final_url=req.final_url,
        abandoned=req.abandoned,
        rating=req.rating,
    )
    return NavFeedbackResponse(
        session_id=session_id,
        expires_at=expires_at,
        **result,
        processing_ms=int((time.perf_counter() - t0) * 1000),
        tokens=TokenUsage(**metrics.snapshot()),
    )


async def _hops_for_decision(
    decision: dict,
    candidates: list[dict],
    current_state_id: str,
    graph_hops: list[dict],
) -> list[dict]:
    """LLM 이 고른 target 까지의 graph 경로 확보.

    사전 조회된 graph_hops 는 LLM 호출 전에 서버가 찍은 한 후보에 대한 것이라,
    LLM 이 다른 후보를 고르면 경로가 무효가 되어 direct_navigate 로 강등됐다 —
    같은 쿼리가 실행마다 graph_path/direct_navigate 로 갈리던 비결정성의 주원인.
    선택된 target 이 사전 조회와 다르면 그 target 까지 재조회한다.
    """
    raw_idx = decision.get("target_index")
    if not (type(raw_idx) is int and 0 <= raw_idx < len(candidates)):
        return graph_hops
    target_state = candidates[raw_idx].get("state_id") or ""
    if not current_state_id or not target_state or target_state == current_state_id:
        return graph_hops
    if graph_hops and graph_hops[-1].get("to_state_id") == target_state:
        return graph_hops
    try:
        hops = await graph.shortest_path(current_state_id, target_state)
    except Exception as err:
        _log.warning("graph re-query for decided target failed (%s)", err)
        return graph_hops
    return hops or graph_hops


def _derive_resolution(
    *,
    target: TargetElement,
    current_state_id: str,
    graph_hops: list[dict],
    current_elements,
    direct_url: str | None,
    used_official: bool,
) -> tuple[str, list[dict]]:
    """target 이 정해지면 resolution 은 서버 사실에서 유일하게 도출된다.

    현재 state 일치 → graph 도달 → 현재 페이지 링크 → fallback URL 순.
    LLM 에게 resolution 을 묻고 검증하던 구조는 힌트가 사실과 어긋날 때마다
    결정 전체를 폐기해 (all-or-nothing) 옳은 target 선택까지 버렸다.
    """
    if current_state_id and target.state_id == current_state_id:
        return "same_page", []
    if graph_hops and graph_hops[-1].get("to_state_id") == target.state_id:
        return "graph_path", _graph_navigation_raw(graph_hops)
    link = _find_link_to(target.url, current_elements)
    if link is not None:
        return "find_link", [_link_click_raw(link)]
    if used_official and direct_url and target.url == direct_url:
        return "official_lookup", [{"type": "navigate", "url": direct_url}]
    return "direct_navigate", [{"type": "navigate", "url": target.url}]


# ── LLM 응답 → QueryResponse ───────────────────────────────────────
# LLM 은 target 인덱스만 고른다. resolution 과 navigation_path 는 여기서 서버
# 사실로부터 결정적으로 도출/생성한다 — LLM 출력 중 검증할 것은 인덱스 범위뿐.
def _build_from_llm(
    *,
    decision: dict,
    candidates: list[dict],
    graph_hops: list[dict],
    current_state_id: str,
    current_elements,
    direct_url: str | None,
    used_official: bool,
    session_id: str,
    expires_at: str,
    t0: float,
) -> QueryResponse:
    raw_target_idx = decision.get("target_index")
    raw_target_element_idx = decision.get("target_element_index")
    # 모델이 "없음" 을 -1 대신 null/누락으로 표현하는 경우 — 기각하지 않고 수용
    if raw_target_element_idx is None:
        raw_target_element_idx = -1
    reasoning = (decision.get("reasoning") or "").strip()
    notice = decision.get("notice")
    if isinstance(notice, str):
        notice = notice.strip() or None
    else:
        notice = None

    # target
    selected: dict | None = None
    if type(raw_target_idx) is int and 0 <= raw_target_idx < len(candidates):
        selected = candidates[raw_target_idx]
        targets = selected.get("target_elements") or []
        if raw_target_element_idx != -1 and not (
            type(raw_target_element_idx) is int
            and 0 <= raw_target_element_idx < len(targets)
        ):
            raise ValueError("invalid target_element_index")
        target = _to_target(selected, raw_target_element_idx)
        alternatives = [
            _to_target(c)
            for i, c in enumerate(candidates)
            if i != raw_target_idx
        ][:2]
    elif raw_target_idx == -1 and direct_url:
        target = TargetElement(state_id="", url=direct_url, xpath="", tag="", text="")
        alternatives = []
    else:
        raise ValueError("invalid target_index")

    resolution, nav_raw = _derive_resolution(
        target=target,
        current_state_id=current_state_id,
        graph_hops=graph_hops,
        current_elements=current_elements,
        direct_url=direct_url,
        used_official=used_official,
    )
    hint = decision.get("resolution")
    if isinstance(hint, str) and hint and hint != resolution:
        _log.info(
            "LLM resolution hint %r ignored — derived %r from server facts",
            hint, resolution,
        )
    if resolution == "graph_path" and "그래프 경로" not in reasoning:
        reasoning = f"저장된 그래프 경로를 사용합니다. {reasoning}".strip()
    # 요소 특정 실패 — 클라이언트가 할 수 있는 액션이 없으므로 사용자에게 안내
    if resolution == "same_page" and raw_target_element_idx == -1 and notice is None:
        notice = (
            "현재 페이지가 요청과 가장 관련 있지만 정확한 요소를 특정하지 "
            "못했습니다. 찾는 버튼/메뉴 이름을 알려주시면 강조해 드릴게요."
        )
    nav_path: list[NavigationStep] = []
    for raw in nav_raw:
        action = _parse_action(raw)
        if action is None:
            raise ValueError("navigation_path contains an invalid action")
        nav_path.append(action)

    if resolution != "same_page":
        meta = selected or {}
        if not meta.get("is_login_page") and not meta.get("requires_auth"):
            meta = auth.detect(target.url, [])
        auth_notice, wait = _auth_notice_and_wait(meta, target.url)
        if auth_notice:
            notice = auth_notice
        if wait is not None and not any(
            isinstance(action, WaitForUserAction) for action in nav_path
        ):
            nav_path.append(wait)

    return QueryResponse(
        session_id=session_id,
        expires_at=expires_at,
        target_element=target,
        alternatives=alternatives,
        navigation_path=nav_path,
        reasoning=reasoning,
        resolution=resolution,  # type: ignore[arg-type]
        notice=notice,
        processing_ms=int((time.perf_counter() - t0) * 1000),
        tokens=TokenUsage(**metrics.snapshot()),
    )


_ACTION_BUILDERS = {
    "navigate": lambda r: NavigateAction(url=r["url"]),
    "click": lambda r: ClickAction(
        xpath=r.get("xpath", ""),
        semantic_locator=r.get("semantic_locator"),
        trigger_key=r.get("trigger_key"),
        from_state_id=r.get("from_state_id"),
        to_state_id=r.get("to_state_id"),
        action_type=r.get("action_type"),
    ),
    "click_text": lambda r: ClickTextAction(text=r["text"]),
    "type": lambda r: TypeAction(xpath=r["xpath"], value=r["value"]),
    "select": lambda r: SelectAction(
        xpath=r.get("xpath", ""),
        value=r["value"],
        semantic_locator=r.get("semantic_locator"),
        trigger_key=r.get("trigger_key"),
        from_state_id=r.get("from_state_id"),
        to_state_id=r.get("to_state_id"),
        action_type=r.get("action_type"),
    ),
    "wait_for_user": lambda r: WaitForUserAction(
        instruction=r.get("instruction", "")
    ),
}


def _parse_action(raw: dict) -> NavigationStep | None:
    if not isinstance(raw, dict):
        return None
    t = raw.get("type")
    builder = _ACTION_BUILDERS.get(t)  # type: ignore[arg-type]
    if builder is None:
        return None
    try:
        return builder(raw)
    except (KeyError, ValidationError, TypeError):
        return None


# 현재 페이지 링크 element → click 액션 raw. semantic_locator 우선, 없으면 text, xpath 순.
def _link_click_raw(link) -> dict:
    if getattr(link, "semantic_locator", None):
        return {
            "type": "click",
            "xpath": getattr(link, "xpath", "") or "",
            "semantic_locator": link.semantic_locator,
        }
    text = (getattr(link, "text", "") or "").strip()
    if text:
        return {"type": "click_text", "text": text}
    return {"type": "click", "xpath": getattr(link, "xpath", "") or ""}


# ── Fallback: 결정적 ──────────────────────────────────────────────
def _build_deterministic(
    *,
    candidates: list[dict],
    graph_hops: list[dict],
    current_state_id: str,
    current_url: str,
    current_elements,
    operation: str | None,
    value: str | None,
    keyword: str,
    direct_url: str | None,
    used_official: bool,
    used_direct: bool,
    session_id: str,
    expires_at: str,
    t0: float,
) -> QueryResponse:
    nav_path: list[NavigationStep] = []
    resolution: str
    selected_candidate: dict | None = None

    if not candidates and direct_url:
        target = TargetElement(state_id="", url=direct_url, xpath="", tag="", text="")
        nav_path.append(NavigateAction(url=direct_url))
        resolution = "official_lookup" if used_official else "direct_navigate"
        alternatives: list[TargetElement] = []
    else:
        # 현재 페이지 우선 + 점수 차이 임계치
        current_hits = (
            [c for c in candidates if c["state_id"] == current_state_id]
            if current_state_id
            else []
        )
        if current_hits:
            best_current = current_hits[0]
            best_overall = candidates[0]
            if (
                best_overall["state_id"] != current_state_id
                and best_overall["rerank_score"] - best_current["rerank_score"] > 0.15
            ):
                top = best_overall
            else:
                top = best_current
        else:
            top = candidates[0]
        selected_candidate = top
        target_index = _best_target_element_index(
            top,
            keyword=keyword,
            element_name=keyword,
            operation=operation,
        )
        target = _to_target(top, target_index)
        alternatives = [
            _to_target(c)
            for c in candidates
            if c["state_id"] != top["state_id"]
        ][:2]

        if current_state_id and top["state_id"] == current_state_id:
            resolution = "same_page"
        else:
            if graph_hops and graph_hops[-1].get("to_state_id") == top.get("state_id"):
                for raw in _graph_navigation_raw(graph_hops):
                    action = _parse_action(raw)
                    if action is not None:
                        nav_path.append(action)
                resolution = "graph_path"
            elif _same_site(current_url, top["url"]):
                link = _find_link_to(top["url"], current_elements)
                if link is not None:
                    action = _parse_action(_link_click_raw(link))
                    if action is not None:
                        nav_path.append(action)
                    resolution = "find_link"
                else:
                    nav_path.append(NavigateAction(url=top["url"]))
                    resolution = "direct_navigate"
            else:
                nav_path.append(NavigateAction(url=top["url"]))
                resolution = "official_lookup" if used_official else "direct_navigate"

    # auth notice + wait_for_user — 메타는 실제 선택된 후보에서 읽는다
    notice: str | None = None
    if resolution != "same_page":
        meta = {
            "is_login_page": bool(
                selected_candidate.get("is_login_page") if selected_candidate else False
            ),
            "requires_auth": bool(
                selected_candidate.get("requires_auth") if selected_candidate else False
            ),
        }
        if not any(meta.values()):
            meta = auth.detect(target.url, [])
        notice, wait = _auth_notice_and_wait(meta, target.url)
        if wait is not None:
            nav_path.append(wait)

    reasoning = _fallback_reasoning(
        resolution=resolution,
        keyword=keyword,
        target=target,
        steps=len(nav_path),
        used_official=used_official,
        used_direct=used_direct,
    )

    return QueryResponse(
        session_id=session_id,
        expires_at=expires_at,
        target_element=target,
        alternatives=alternatives,
        navigation_path=nav_path,
        reasoning=reasoning,
        resolution=resolution,  # type: ignore[arg-type]
        notice=notice,
        processing_ms=int((time.perf_counter() - t0) * 1000),
        tokens=TokenUsage(**metrics.snapshot()),
    )


def _auth_notice_and_wait(
    meta: dict, target_url: str
) -> tuple[str | None, WaitForUserAction | None]:
    host = _hostname(target_url) or "?"
    if meta.get("is_login_page"):
        return (f"{host} 의 로그인 페이지로 이동합니다. 로그인 후 다시 요청하세요.", None)
    if meta.get("requires_auth"):
        return (
            f"{host} 의 이동 대상 페이지는 로그인이 필요할 수 있습니다. "
            "사이트 도착 후 로그인 상태를 확인하세요.",
            WaitForUserAction(
                instruction="로그인이 필요하면 로그인을 마친 뒤 '계속' 을 눌러주세요."
            ),
        )
    return (None, None)


def _fallback_reasoning(
    *,
    resolution: str,
    keyword: str,
    target: TargetElement,
    steps: int,
    used_official: bool,
    used_direct: bool,
) -> str:
    host = _hostname(target.url) or "?"
    src = (
        "site_rules direct"
        if used_direct
        else ("Wikidata 공식 도메인" if used_official else None)
    )
    if resolution == "same_page":
        return f"현재 페이지가 '{keyword}' 요청과 가장 적합 — 페이지 내 요소는 클라이언트가 매칭 (fallback)."
    if resolution == "graph_path":
        return f"{host} 까지 그래프 경로 {steps}-hop 사용 (fallback)."
    if resolution == "find_link":
        return f"현재 페이지 링크로 {host} 로 이동 (fallback)."
    if resolution == "official_lookup":
        return f"{src or '공식 도메인'} 으로 {host} 직접 navigate (fallback)."
    if used_direct:
        return f"site_rules direct 서비스 URL로 {host} 직접 navigate."
    return f"인덱스/그래프 부족 — {host} 로 navigate 폴백."
