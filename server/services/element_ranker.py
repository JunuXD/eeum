"""사용자 query와 의미적으로 가장 가까운 DOM element top-K만 추리는 in-memory ranker.

/plan 흐름은 사전 인덱싱 없이 매 요청마다 호출되므로, Qdrant 왕복 없이
배치 임베딩 한 번 + 코사인 정렬로 처리한다.
"""
from __future__ import annotations

import math

from models.schemas import DomElement
from services import embedding


def _text_for_ranking(el: DomElement) -> str:
    parts: list[str] = [el.tag]
    for v in (el.aria_label, el.placeholder, el.text, el.name, el.role, el.id):
        if v:
            parts.append(v)
    if el.href:
        parts.append(el.href[:80])
    return " ".join(parts)


def _cosine(a: list[float], b: list[float]) -> float:
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


_ACTIONABLE_TAGS = {"input", "textarea", "select", "button", "a"}
_FORM_TAGS = {"input", "textarea", "select"}


def select_actionable(
    elements: list[DomElement] | None,
    top_n: int = 30,
) -> list[dict]:
    """인덱싱 시점에 페이지의 actionable 요소를 저장용 compact dict 로 추림.

    /navigate 결정자가 도착 페이지의 인터랙션 요소(검색창/주요 버튼)를 미리 알 수
    있도록 Qdrant payload 에 싣는 용도. 임베딩 없이 결정적 — form 입력 > button > a
    순으로 우선하고, 식별 신호 없는 요소·hidden input·중복은 제외.
    """
    buckets: dict[str, list[dict]] = {"form": [], "button": [], "link": []}
    seen: set[tuple[str, str]] = set()
    for el in elements or []:
        tag = (el.tag or "").lower()
        if tag not in _ACTIONABLE_TAGS or not el.xpath:
            continue
        if tag == "input" and (el.type or "").lower() == "hidden":
            continue
        text = (el.text or "").strip()
        ident = (
            text
            or (el.aria_label or "").strip()
            or (el.placeholder or "").strip()
            or (el.name or "").strip()
            or (el.id or "").strip()
        )
        if not ident:
            continue
        key = (tag, ident[:40])
        if key in seen:
            continue
        seen.add(key)
        d: dict = {"tag": tag, "xpath": el.xpath, "text": text[:60]}
        for k in ("aria_label", "placeholder", "type", "name"):
            v = getattr(el, k, None)
            if v:
                d[k] = v[:60]
        if el.href:
            d["href"] = el.href[:200]
        if tag in _FORM_TAGS:
            buckets["form"].append(d)
        elif tag == "button":
            buckets["button"].append(d)
        else:
            buckets["link"].append(d)
    out = buckets["form"] + buckets["button"] + buckets["link"]
    return out[:top_n]


async def rank(
    query: str,
    elements: list[DomElement],
    top_k: int = 50,
) -> list[DomElement]:
    if not elements:
        return []
    if len(elements) <= top_k:
        return elements

    texts = [query] + [_text_for_ranking(e) for e in elements]
    vectors = await embedding.embed(texts)
    q_vec = vectors[0]
    e_vecs = vectors[1:]

    scored = [(i, _cosine(q_vec, v)) for i, v in enumerate(e_vecs)]
    scored.sort(key=lambda t: t[1], reverse=True)
    top_indices = sorted(i for i, _ in scored[:top_k])
    return [elements[i] for i in top_indices]
