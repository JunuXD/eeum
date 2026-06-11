"""POST /navigate — DB 가 page 단위 후보를 만들고 LLM 이 최종 결정.

흐름:
  1. 세션 슬라이딩
  2. cold-start 인덱싱 (현재 DOM 같이 왔으면 — page_summary → 1 vector → upsert_state)
  3. intent.extract → {keyword, site_hint, value, ambiguous, clarifying_question}
  4. 모호하면 clarifying_question 반환 (검색 skip)
  5. site_rules.lookup_direct_service / (필요 시) official_site.lookup → direct_url
  6. Qdrant top-K (page 단위) + 룰 boost → top-5 후보
  7. top 1~2 후보에 대해 graph.shortest_path 미리 조회 (LLM 컨텍스트)
  8. query_llm.decide(...) → target_index + navigation_path + reasoning + resolution + notice
  9. LLM 응답 검증 → QueryResponse. 실패 시 결정적 fallback.
  10. safety.apply — 위험 click/type 을 highlight + wait_for_user 로 치환 (/plan 과 동일)

설계 변경 (element → page 임베딩 후):
  - 후보가 page (state) 단위. payload 에 xpath/tag/text 없음, summary 있음
  - boost 룰에서 aria/tag 의존 제거. same_state / same_domain / path_keyword 만
  - same_page 케이스의 click 액션은 클라이언트가 current_elements 에서 매칭 (nav_path=[])
"""
from __future__ import annotations

import json
import logging
import re
import time
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException
from pydantic import ValidationError

from models.schemas import (
    ClickAction,
    ClickTextAction,
    DomElement,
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
    element_ranker,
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


# intent.extract 에 동봉할 직전 대화 턴 수 (user+assistant pair 2개 = 4 메시지).
# 너무 많이 넣으면 토큰 비용 + 모호한 흐름이 멀리 떨어진 맥락에 끌려갈 수 있어 2턴만.
# 클라이언트가 plan 호출 직전에 user 메시지를 conversations 에 log 하므로 현재 query 와
# 같은 마지막 user 메시지가 history 에 이미 들어있을 가능성이 큼 — +1 더 받아서 trim.
_INTENT_HISTORY_TURNS = 2
_INTENT_HISTORY_LIMIT = _INTENT_HISTORY_TURNS * 2 + 1


_log = logging.getLogger("eeum.query")

_KR_2LD = {"co", "or", "ne", "ac", "go", "re", "pe"}
_INPUT_TAGS = {"input", "textarea"}
_SELECT_TAGS = {"select"}
_WEAK_HIT_THRESHOLD = 0.55
_TOP_K_LLM = 5  # LLM 에 보여줄 후보 수
_VALID_RESOLUTIONS = {
    "same_page",
    "graph_path",
    "find_link",
    "direct_navigate",
    "official_lookup",
    "page_explain",
}

# page-explain 트리거 — query 가 "이 페이지/현재 페이지/여기/이게" 류의 지시 대명사 AND
# "설명/뭐야/어떤 페이지/요약" 류의 동사·명사 둘 다 포함하면 매칭.
# 단독 "이" 는 한국어 일반 단어(이메일/이름)에 포함되므로 명시적 결합형만 허용.
_PAGE_EXPLAIN_DEICTICS_RE = re.compile(
    r"(?:^|\s)(이\s*페이지|이\s*사이트|이\s*화면|이게|이거|현재\s*페이지|현재\s*화면|여기|지금\s*페이지)"
)
_PAGE_EXPLAIN_VERBS_RE = re.compile(
    r"(설명|뭐\s*야|뭐\s*하|어떤\s*(?:곳|페이지|사이트)|무슨\s*(?:곳|페이지|사이트)|용도|기능|역할|개요|요약)"
)


def _is_page_explain(query: str) -> bool:
    if not query:
        return False
    q = query.strip()
    return bool(_PAGE_EXPLAIN_DEICTICS_RE.search(q)) and bool(
        _PAGE_EXPLAIN_VERBS_RE.search(q)
    )


def _registered_domain(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return ""
    if not host:
        return ""
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    if parts[-2] in _KR_2LD and len(parts) >= 3:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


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


# element-level boost 제거. page-level 만 남음.
_BOOSTS = {
    "same_domain": 0.15,
    "same_state": 0.10,
    "path_keyword": 0.05,
    "summary_keyword": 0.11,  # 요약에 질의 토큰이 들어있으면 토큰당 가산 (최대 2)
    "sparse_match": 0.20,  # 하이브리드 sparse 점수 (질의별 max 정규화 0~1) 가중
}


def _boost(hit: dict, keyword: str, current_state_id: str, target_domain: str,
           query: str = "") -> float:
    extra = 0.0
    extra += _BOOSTS["sparse_match"] * float(hit.get("sparse_norm") or 0.0)
    kw_l = (keyword or "").lower()
    if target_domain and _registered_domain(hit.get("url", "")) == target_domain:
        extra += _BOOSTS["same_domain"]
    if hit.get("state_id") == current_state_id:
        extra += _BOOSTS["same_state"]
    if kw_l:
        path = (urlparse(hit.get("url", "")).path or "").lower()
        if kw_l in path:
            extra += _BOOSTS["path_keyword"]
        # 요약 텍스트에 질의 토큰이 실제로 등장하면 가산 — "그 주제를 진짜 다루는"
        # 페이지를 generic 잡식 페이지보다 우대해 오매칭(it뉴스→press, 게임→쇼핑)을 줄임.
        summary = (hit.get("summary") or "").lower()
        if summary:
            toks = [t for t in re.split(r"[\s/]+", kw_l) if len(t) >= 2]
            matched = sum(1 for t in set(toks) if t in summary)
            if matched:
                extra += min(matched, 2) * _BOOSTS["summary_keyword"]
    return extra


def _to_target(hit: dict) -> TargetElement:
    # page 단위 후보는 xpath/tag/text 가 없다. 빈 문자열로 채움.
    return TargetElement(
        state_id=hit.get("state_id") or "",
        url=hit.get("url") or "",
        xpath="",
        tag="",
        text="",
    )


def _find_in_page(keyword: str, elements) -> "object | None":
    """same_page fallback — current_elements 중 keyword 매칭되는 actionable element 찾기.

    button/a 우선, text 또는 aria_label 에 keyword 포함. 가장 짧은 매칭 우선
    (덜 모호한 후보).
    """
    if not keyword or not elements:
        return None
    kw_l = keyword.lower()
    actionable = {"button", "a", "input", "select", "textarea"}
    best = None
    best_len = 10**9
    for el in elements:
        tag = (getattr(el, "tag", "") or "").lower()
        if tag not in actionable:
            continue
        text = (getattr(el, "text", "") or "").strip()
        aria = (getattr(el, "aria_label", "") or "").strip()
        haystack = f"{text} {aria}".lower()
        if kw_l not in haystack:
            continue
        score_len = len(text or aria)
        if score_len < best_len:
            best = el
            best_len = score_len
    return best


def _find_link_to(target_url: str, elements) -> dict | None:
    if not elements:
        return None
    t_host = _hostname(target_url)
    if not t_host:
        return None
    t_path = (urlparse(target_url).path or "").rstrip("/")
    best = None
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
        if best is None:
            best = el
    return best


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

    # ── 1) cold-start 보강 (page 단위 1 vector) ───────────────
    if (
        current_state_id
        and req.current_elements
        and req.current_url is not None
        and req.current_dom_hash is not None
        and not await graph.state_exists(current_state_id)
    ):
        meta = auth.detect(req.current_url, req.current_elements)
        summary = await page_summary.summarize(req.current_url, req.current_elements)
        vector = await embedding.embed_one(summary)
        await vector_store.upsert_state(
            state_id=current_state_id,
            url=req.current_url,
            dom_hash=req.current_dom_hash,
            summary=summary,
            vector=vector,
            is_login_page=meta["is_login_page"],
            requires_auth=meta["requires_auth"],
            elements=element_ranker.select_actionable(req.current_elements),
        )
        await graph.upsert_state(
            current_state_id,
            req.current_url,
            req.current_dom_hash,
            is_login_page=meta["is_login_page"],
            requires_auth=meta["requires_auth"],
        )

    # ── 2) 의도 ───────────────────────────────────────────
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
    site_hint: str | None = parsed.get("site_hint")
    value: str | None = parsed.get("value")
    ambiguous: bool = bool(parsed.get("ambiguous"))
    clarifying: str | None = parsed.get("clarifying_question")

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

    direct = site_rules.lookup_direct_service(req.query)
    if direct:
        _, direct_kw, direct_url = direct
        keyword = direct_kw
        used_direct = True
        if not site_hint:
            site_hint = _hostname(direct_url)

    target_domain = (
        _registered_domain(direct_url) if direct_url
        else (_registered_domain(f"http://{site_hint}") if site_hint else "")
    )

    # ── 3) 임베딩 검색 (page 단위)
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

    # ── 4) 룰 boost re-rank → top-5
    ranked = []
    for h in raw_hits:
        s = float(h.get("score") or 0.0)
        ranked.append({**h, "rerank_score": s + _boost(h, keyword, current_state_id, target_domain, req.query)})
    ranked.sort(key=lambda x: x["rerank_score"], reverse=True)

    if target_domain:
        same = [h for h in ranked if _registered_domain(h.get("url", "")) == target_domain]
        if same:
            ranked = same

    candidates = ranked[:_TOP_K_LLM]

    # 후보도 fallback_url 도 없으면 404
    if not candidates and not direct_url:
        raise HTTPException(status_code=404, detail="No matching element found")

    # ── 5) graph hops 미리 (top 1~2 후보 대상)
    # 출발 노드를 resolve_start 로 해석 — 정확일치 실패 시 같은 URL 노드로 폴백.
    # (콘텐츠 허브는 dom_hash 가 흔들려 정확일치가 자주 실패하므로 필수)
    graph_hops: list[dict] = []
    start_sid = (
        await graph.resolve_start(current_state_id, req.current_url)
        if current_state_id
        else None
    )
    if start_sid and candidates:
        for cand in candidates[:2]:
            if cand["state_id"] == start_sid:
                continue
            hops = await graph.shortest_path(start_sid, cand["state_id"])
            if hops:
                graph_hops = hops
                break

    # ── 6) LLM 결정자 호출
    # 피드백 루프가 검증한 과거 성공 사례 — /plan 의 few-shot 과 대칭
    fs_examples = await navigate_few_shot.retrieve(req.query)
    try:
        decision = await query_llm.decide(
            query=req.query,
            keyword=keyword,
            value=value,
            site_hint=site_hint,
            candidates=candidates,
            graph_hops=graph_hops,
            current_url=req.current_url,
            current_state_id=current_state_id or None,
            current_elements=req.current_elements or [],
            direct_url=direct_url,
            used_direct=used_direct,
            used_official=used_official,
            few_shot_examples=fs_examples,
        )
        resp = _build_from_llm(
            decision=decision,
            candidates=candidates,
            graph_hops=graph_hops,
            current_state_id=current_state_id,
            direct_url=direct_url,
            used_official=used_official,
            session_id=session_id,
            expires_at=expires_at,
            t0=t0,
        )
        return _finalize(resp, req, candidates, graph_hops)
    except (json.JSONDecodeError, ValidationError, KeyError, ValueError, IndexError) as err:
        _log.warning("query_llm parse failed (%s) — fallback to deterministic", err)
    except Exception as err:  # network/timeout 등
        _log.warning("query_llm call failed (%s) — fallback to deterministic", err)

    # ── 7) Fallback: 결정적 로직
    resp = _build_deterministic(
        candidates=candidates,
        graph_hops=graph_hops,
        current_state_id=current_state_id,
        current_url=req.current_url or "",
        current_elements=req.current_elements or [],
        value=value,
        keyword=keyword,
        direct_url=direct_url,
        used_official=used_official,
        used_direct=used_direct,
        session_id=session_id,
        expires_at=expires_at,
        t0=t0,
    )
    return _finalize(resp, req, candidates, graph_hops)


def _finalize(
    resp: QueryResponse,
    req: QueryRequest,
    candidates: list[dict],
    graph_hops: list[dict],
) -> QueryResponse:
    # safety 후처리 후 등록 — 클라이언트가 실제로 받는 navigation_path 기준으로
    # step↔edge 매핑이 잡혀야 피드백 인덱스가 어긋나지 않는다.
    resp = _apply_safety(resp, req.current_elements or [], candidates)
    resp.navigation_id = feedback.register(
        session_id=resp.session_id,
        query=req.query,
        resolution=resp.resolution,
        target_url=resp.target_element.url,
        nav_path=resp.navigation_path,
        graph_hops=graph_hops,
    )
    return resp


@router.post("/navigate/feedback", response_model=NavFeedbackResponse)
async def navigate_feedback(req: NavFeedbackRequest) -> NavFeedbackResponse:
    metrics.start()
    t0 = time.perf_counter()
    session_id, expires_at = await session.touch_or_create(req.session_id)
    result = await feedback.apply(
        navigation_id=req.navigation_id,
        steps=req.steps,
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


def _apply_safety(
    resp: QueryResponse, elements, candidates: list[dict] | None = None
) -> QueryResponse:
    # /plan 과 동일한 결정적 게이트. 검사 풀 = 현재 페이지 elements + 선택된 target
    # 후보의 저장 요소(인덱싱 스냅샷) — 도착 페이지 대상 click/type 도 xpath 로 검사
    # 가능. 풀에 없는 미래 hop 은 ClickTextAction 의 text 검사가 커버한다.
    pool = list(elements)
    for c in candidates or []:
        if c.get("state_id") == resp.target_element.state_id:
            pool.extend(_stored_to_dom(c.get("elements") or []))
            break
    resp.navigation_path = safety.apply(resp.navigation_path, pool)
    return resp


def _stored_to_dom(stored: list) -> list[DomElement]:
    out: list[DomElement] = []
    for d in stored:
        if not isinstance(d, dict) or not d.get("tag") or not d.get("xpath"):
            continue
        try:
            out.append(
                DomElement(**{k: v for k, v in d.items() if k in DomElement.model_fields})
            )
        except ValidationError:
            continue
    return out


# ── LLM 응답 → QueryResponse ───────────────────────────────────────
def _build_from_llm(
    *,
    decision: dict,
    candidates: list[dict],
    graph_hops: list[dict],
    current_state_id: str,
    direct_url: str | None,
    used_official: bool,
    session_id: str,
    expires_at: str,
    t0: float,
) -> QueryResponse:
    raw_target_idx = decision.get("target_index")
    nav_raw = decision.get("navigation_path") or []
    reasoning = (decision.get("reasoning") or "").strip()
    resolution = decision.get("resolution") or "direct_navigate"
    if resolution not in _VALID_RESOLUTIONS:
        resolution = "direct_navigate"
    notice = decision.get("notice")
    if isinstance(notice, str):
        notice = notice.strip() or None
    else:
        notice = None

    # target
    if isinstance(raw_target_idx, int) and 0 <= raw_target_idx < len(candidates):
        target = _to_target(candidates[raw_target_idx])
        alternatives = [
            _to_target(c)
            for i, c in enumerate(candidates)
            if i != raw_target_idx
        ][:2]
    elif direct_url:
        target = TargetElement(state_id="", url=direct_url, xpath="", tag="", text="")
        alternatives = []
    elif candidates:
        target = _to_target(candidates[0])
        alternatives = [_to_target(c) for c in candidates[1:3]]
    else:
        raise ValueError("no candidates and no direct_url")

    # navigation_path — 각 action 을 Pydantic 으로 검증 (환각/잘못된 type 제거)
    nav_path: list[NavigationStep] = []
    for raw in nav_raw:
        action = _parse_action(raw)
        if action is not None:
            nav_path.append(action)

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
    "click": lambda r: ClickAction(xpath=r["xpath"]),
    "click_text": lambda r: ClickTextAction(text=r["text"]),
    "type": lambda r: TypeAction(xpath=r["xpath"], value=r["value"]),
    "select": lambda r: SelectAction(xpath=r["xpath"], value=r["value"]),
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


# ── Fallback: 결정적 ──────────────────────────────────────────────
def _build_deterministic(
    *,
    candidates: list[dict],
    graph_hops: list[dict],
    current_state_id: str,
    current_url: str,
    current_elements,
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
        target = _to_target(top)
        alternatives = [
            _to_target(c)
            for c in candidates
            if c["state_id"] != top["state_id"]
        ][:2]

        if current_state_id and top["state_id"] == current_state_id:
            # same_page: current_elements 에서 keyword 매칭으로 click(_text) 1개 채움
            resolution = "same_page"
            el = _find_in_page(keyword, current_elements)
            if el is not None:
                text = (getattr(el, "text", "") or "").strip()
                if text:
                    nav_path.append(ClickTextAction(text=text))
                else:
                    nav_path.append(ClickAction(xpath=getattr(el, "xpath", "")))
        else:
            if graph_hops and graph_hops[-1].get("to_url") == top.get("url"):
                for hop in graph_hops:
                    if _same_site(hop["from_url"], hop["to_url"]):
                        if hop.get("trigger_text"):
                            nav_path.append(ClickTextAction(text=hop["trigger_text"]))
                        elif hop.get("trigger_xpath"):
                            nav_path.append(ClickAction(xpath=hop["trigger_xpath"]))
                        else:
                            nav_path.append(NavigateAction(url=hop["to_url"]))
                    else:
                        nav_path.append(NavigateAction(url=hop["to_url"]))
                resolution = "graph_path"
            elif _same_site(current_url, top["url"]):
                link = _find_link_to(top["url"], current_elements)
                if link is not None and (link.text or "").strip():
                    nav_path.append(ClickTextAction(text=link.text.strip()))
                    resolution = "find_link"
                elif link is not None:
                    nav_path.append(ClickAction(xpath=link.xpath))
                    resolution = "find_link"
                else:
                    nav_path.append(NavigateAction(url=top["url"]))
                    resolution = "direct_navigate"
            else:
                nav_path.append(NavigateAction(url=top["url"]))
                resolution = "official_lookup" if used_official else "direct_navigate"

    # form-input — page 단위라 target.tag 가 비어있다. value 가 있어도 type/select 액션은
    # 클라이언트가 도착 페이지에서 처리해야 하므로 여기선 넣지 않는다.
    # (LLM 결정자 경로에서는 LLM 이 알아서 type/select 를 nav_path 끝에 넣을 수 있음.)
    _ = value, _INPUT_TAGS, _SELECT_TAGS  # silence linter

    # auth notice + wait_for_user
    notice: str | None = None
    if resolution != "same_page":
        meta = {
            "is_login_page": bool(
                candidates[0].get("is_login_page") if candidates else False
            ),
            "requires_auth": bool(
                candidates[0].get("requires_auth") if candidates else False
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
    return f"인덱스/그래프 부족 — {host} 로 navigate 폴백."
