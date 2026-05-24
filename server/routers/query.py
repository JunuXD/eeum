"""POST /query — DB 가 후보를 만들고 LLM 이 최종 결정.

흐름:
  1. 세션 슬라이딩
  2. cold-start 인덱싱 (현재 DOM 같이 왔으면)
  3. intent.extract → {keyword, site_hint, value}
  4. site_rules.lookup_direct_service / (필요 시) official_site.lookup → direct_url
  5. Qdrant top-30 + 룰 boost → top-5 후보
  6. top 1~2 후보에 대해 graph.shortest_path 미리 조회 (LLM 컨텍스트)
  7. query_llm.decide(...) → target_index + navigation_path + reasoning + resolution + notice
  8. LLM 응답 검증 → QueryResponse. 실패 시 결정적 fallback.
"""
from __future__ import annotations

import json
import logging
import time
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException
from pydantic import ValidationError

from models.schemas import (
    ClickAction,
    ClickTextAction,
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
    embedding,
    graph,
    intent,
    metrics,
    official_site,
    query_llm,
    session,
    site_rules,
    vector_store,
)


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
}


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


router = APIRouter(tags=["query"])


_BOOSTS = {
    "aria_match": 0.30,
    "tag_actionable": 0.05,
    "same_domain": 0.15,
    "same_state": 0.10,
    "path_keyword": 0.05,
}


def _boost(hit: dict, keyword: str, current_state_id: str, target_domain: str) -> float:
    extra = 0.0
    kw_l = (keyword or "").lower()
    aria = (hit.get("aria_label") or "").lower()
    if kw_l and aria and kw_l in aria:
        extra += _BOOSTS["aria_match"]
    if hit.get("tag") in ("button", "a"):
        extra += _BOOSTS["tag_actionable"]
    if target_domain and _registered_domain(hit.get("url", "")) == target_domain:
        extra += _BOOSTS["same_domain"]
    if hit.get("state_id") == current_state_id:
        extra += _BOOSTS["same_state"]
    if kw_l:
        path = (urlparse(hit.get("url", "")).path or "").lower()
        if kw_l in path:
            extra += _BOOSTS["path_keyword"]
    return extra


def _to_target(hit: dict) -> TargetElement:
    return TargetElement(
        state_id=hit.get("state_id") or "",
        url=hit.get("url") or "",
        xpath=hit.get("xpath") or "",
        tag=hit.get("tag") or "",
        text=hit.get("text", "") or "",
    )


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


@router.post("/query", response_model=QueryResponse)
async def query(req: QueryRequest) -> QueryResponse:
    metrics.start()
    t0 = time.perf_counter()

    session_id, expires_at = await session.touch_or_create(req.session_id)
    current_state_id = req.current_state_id or ""

    # ── 1) cold-start 보강 ─────────────────────────────────
    if (
        current_state_id
        and req.current_elements
        and req.current_url is not None
        and req.current_dom_hash is not None
        and not await graph.state_exists(current_state_id)
    ):
        meta = auth.detect(req.current_url, req.current_elements)
        element_texts = [
            embedding.element_text(e.tag, e.xpath, e.aria_label, e.text)
            for e in req.current_elements
        ]
        element_vectors = await embedding.embed(element_texts)
        pairs = [
            (e.model_dump(), v) for e, v in zip(req.current_elements, element_vectors)
        ]
        await vector_store.upsert_elements(
            state_id=current_state_id,
            url=req.current_url,
            dom_hash=req.current_dom_hash,
            elements_with_vectors=pairs,
            is_login_page=meta["is_login_page"],
            requires_auth=meta["requires_auth"],
        )
        await graph.upsert_state(
            current_state_id,
            req.current_url,
            req.current_dom_hash,
            is_login_page=meta["is_login_page"],
            requires_auth=meta["requires_auth"],
        )

    # ── 2) 의도 ───────────────────────────────────────────
    parsed = await intent.extract(req.query)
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

    # ── 3) 임베딩 검색
    query_vector = await embedding.embed_one(keyword)
    raw_hits = await vector_store.search(query_vector, top_k=30)
    best_score = float(raw_hits[0].get("score") or 0.0) if raw_hits else 0.0

    # 검색 약함 + hint 없음 → Wikidata 보강
    if not site_hint and not direct_url and best_score < _WEAK_HIT_THRESHOLD:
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
        ranked.append({**h, "rerank_score": s + _boost(h, keyword, current_state_id, target_domain)})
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
    graph_hops: list[dict] = []
    if current_state_id and candidates:
        for cand in candidates[:2]:
            if cand["state_id"] == current_state_id:
                continue
            hops = await graph.shortest_path(current_state_id, cand["state_id"])
            if hops:
                graph_hops = hops
                break

    # ── 6) LLM 결정자 호출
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
        )
        return _build_from_llm(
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
    except (json.JSONDecodeError, ValidationError, KeyError, ValueError, IndexError) as err:
        _log.warning("query_llm parse failed (%s) — fallback to deterministic", err)
    except Exception as err:  # network/timeout 등
        _log.warning("query_llm call failed (%s) — fallback to deterministic", err)

    # ── 7) Fallback: 결정적 로직
    return _build_deterministic(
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
            if (c["state_id"], c["xpath"]) != (top["state_id"], top["xpath"])
        ][:2]

        if current_state_id and top["state_id"] == current_state_id:
            resolution = "same_page"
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

    # form-input
    tag_l = (target.tag or "").lower()
    if value:
        if tag_l in _INPUT_TAGS:
            nav_path.append(TypeAction(xpath=target.xpath, value=value))
        elif tag_l in _SELECT_TAGS:
            nav_path.append(SelectAction(xpath=target.xpath, value=value))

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
    snippet = (target.text or "").strip().replace("\n", " ")
    if len(snippet) > 24:
        snippet = snippet[:24] + "…"
    label = f"'{snippet}'" if snippet else f"<{target.tag or '?'}>"
    src = (
        "site_rules direct"
        if used_direct
        else ("Wikidata 공식 도메인" if used_official else None)
    )
    if resolution == "same_page":
        return f"현재 페이지에서 '{keyword}' 와 가장 가까운 요소 {label} 선택 (fallback)."
    if resolution == "graph_path":
        return f"{host} 의 {label} 로 가는 그래프 경로 {steps}-hop 사용 (fallback)."
    if resolution == "find_link":
        return f"현재 페이지 링크로 {host} 의 {label} 로 이동 (fallback)."
    if resolution == "official_lookup":
        return f"{src or '공식 도메인'} 으로 {host} 직접 navigate (fallback)."
    return f"인덱스/그래프 부족 — {host} 로 navigate 폴백."
