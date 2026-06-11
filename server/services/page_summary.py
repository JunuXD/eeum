"""페이지 단위 요약 — Qdrant 임베딩의 입력 텍스트를 만든다.

`/dom/state` 수집 경로에서 호출. 출력 텍스트가
검색 친화적이어야 vector search 가 잘 동작하므로, 페이지의 주요 기능 + 사용자가
검색할 만한 키워드/동의어를 담도록 prompt 에 명시한다.

길이는 페이지 복잡도에 따라 가변 — 단순한 페이지는 1~2줄, 복잡한 대시보드는
필요한 만큼 (대략 최대 8줄) 길게.
"""
from __future__ import annotations

import re

from openai import AsyncOpenAI

from core.config import settings
from services import metrics


_client: AsyncOpenAI | None = None
_NOISE_NAME_RE = re.compile(
    r"(광고|ad\b|sponsored|프로모션|promotion|배너|banner|닫기|close|더보기|more)",
    re.IGNORECASE,
)


def _openai() -> AsyncOpenAI:
    global _client
    if _client is None:
        _client = AsyncOpenAI(api_key=settings.openai_api_key)
    return _client


SYSTEM_PROMPT = """너는 웹페이지의 인터랙션 요소 목록을 받고, 그 페이지를
"한국어 자연어 한 덩어리" 로 요약하는 작업을 한다. 이 요약은 벡터 검색의 입력이
되므로, 사용자가 자연어로 "~ 하고 싶어" 라고 말했을 때 매칭이 잘 되는 표현으로 써라.

규칙:
- 페이지 정체성 신호(title, active_navigation, headings, main_content)를 가장 신뢰하라.
- active_navigation은 현재 선택된 메뉴/탭이다. 비활성 메뉴보다 강한 목적지 신호다.
- available_actions는 이 페이지에서 다른 곳으로 이동하거나 조작할 수 있는 요소다.
  비활성 전역 메뉴가 있다는 이유만으로 그 메뉴의 목적 페이지라고 요약하지 마라.
- "현재 페이지가 무엇인지/도착하면 무엇을 볼 수 있는지"를 중심으로 쓰고,
  "다른 페이지로 이동할 수 있다"는 내용은 보조적으로만 사용하라.
- 한국어로만 작성. URL/영문 토큰은 의미 있을 때만 포함.
- 페이지가 **단순하면 1~2줄로 짧게** (예: 로그인 폼, 빈 페이지, 단일 검색창).
- 페이지가 **복잡하면 (여러 섹션, CTA 다수, 대시보드 등) 필요한 만큼 충분히 길게**
  써도 좋다. 대략 최대 8줄.
- 포함해야 할 것:
  1) 이 페이지가 무엇인지 한 문장 (예: "쇼핑몰 장바구니 페이지").
  2) 사용자가 여기서 할 수 있는 주요 행동/기능.
  3) 사용자가 자연어로 검색할 만한 핵심 키워드와 흔한 동의어
     (예: "장바구니/카트/cart", "결제/주문하기/checkout").
- 마크다운/번호 매기기/줄바꿈 과다 금지. 의미 단위로 자연스럽게 풀어쓰기.
- 동적 콘텐츠(타임스탬프, 알림 배지 숫자, 광고 문구)는 적지 마라.
- 응답은 요약 텍스트 그 자체만. JSON 이나 wrapping 금지.
"""


# 사용자에게 직접 보여주는 페이지 설명 (page-explain 응답용). summarize 와 분리되어
# 있어야 하는 이유: summarize 는 임베딩 매칭 최적화를 위해 "~하고 싶어", "결제/주문하기/
# checkout" 같은 검색 친화적 동의어 나열을 일부러 넣음. 그대로 사용자에게 보여주면
# 부자연스러운 동어반복이 됨.
DESCRIBE_PROMPT = """너는 웹페이지의 인터랙션 요소 목록을 받고, 사용자에게 직접
"이 페이지가 어떤 곳인지" 를 한국어로 짧게 설명하는 작업을 한다.

규칙:
- 평서체 한국어 자연어 2~4문장.
- 보이는 인터랙션 요소(주요 버튼/링크/입력란 1~3개)를 자연스럽게 언급. 다 나열하지 마라.
- 추측 금지. 요소 텍스트와 URL 도메인만 근거. 알 수 없으면 "보이는 요소로는 …" 식으로 한정.
- 동적 콘텐츠(시간/광고/배지 숫자) 금지. 마크다운/번호/이모지 금지.
- 응답은 설명 텍스트 그 자체만. JSON 이나 wrapping 금지.
"""


def _identity_dict(page_identity) -> dict:
    if page_identity is None:
        return {}
    if isinstance(page_identity, dict):
        return page_identity
    if hasattr(page_identity, "model_dump"):
        return page_identity.model_dump()
    return {
        key: getattr(page_identity, key, None)
        for key in ("title", "active_navigation", "headings", "main_content")
    }


def _format_elements(url: str, elements, page_identity=None) -> str:
    identity = _identity_dict(page_identity)
    lines: list[str] = [
        f"URL: {url}",
        "[page_identity]",
        f"title: {identity.get('title') or ''}",
        f"active_navigation: {identity.get('active_navigation') or []}",
        f"headings: {identity.get('headings') or []}",
        f"main_content: {identity.get('main_content') or []}",
        "[available_actions]",
    ]
    for e in elements[:80]:  # 너무 길면 자름 — 요약에 큰 영향 없음
        tag = getattr(e, "tag", "?") or "?"
        text = (getattr(e, "text", "") or "").strip().replace("\n", " ")[:80]
        aria = (getattr(e, "aria_label", "") or "")[:60]
        role = getattr(e, "role", "") or ""
        href = getattr(e, "href", "") or ""
        parts = [tag]
        if text:
            parts.append(f"text={text!r}")
        if aria:
            parts.append(f"aria={aria!r}")
        if role:
            parts.append(f"role={role}")
        if href:
            parts.append(f"href={href}")
        lines.append("- " + " ".join(parts))
    if len(elements) > 80:
        lines.append(f"... (+{len(elements) - 80}개 생략)")
    return "\n".join(lines)


def element_names(elements, limit: int = 80) -> list[str]:
    """Return stable, short interactive names for candidate reranking."""
    names: list[str] = []
    seen: set[str] = set()
    for element in elements:
        locator = getattr(element, "semantic_locator", None) or {}
        candidates = (
            locator.get("accessible_name"),
            getattr(element, "aria_label", None),
            getattr(element, "text", None),
            getattr(element, "placeholder", None),
        )
        for candidate in candidates:
            name = " ".join(str(candidate or "").split()).strip()
            if not name or len(name) > 60 or _NOISE_NAME_RE.search(name):
                continue
            key = name.casefold()
            if key in seen:
                continue
            seen.add(key)
            names.append(name)
            break
        if len(names) >= limit:
            break
    return names


def target_elements(elements, limit: int = 80) -> list[dict]:
    """Preserve D2Snap-style interactive targets without storing the full DOM."""
    targets: list[dict] = []
    actionable = {"a", "button", "input", "select", "textarea", "form", "details", "summary"}
    container_tags = {"body", "main", "section", "article", "nav", "header", "footer", "aside"}
    for element in elements:
        tag = (getattr(element, "tag", "") or "").lower()
        locator = getattr(element, "semantic_locator", None) or {}
        role = locator.get("role") or getattr(element, "role", None)
        if tag not in actionable and role not in {"button", "link", "checkbox", "radio", "menuitem", "tab"}:
            continue
        xpath = getattr(element, "xpath", "") or ""
        hierarchy = []
        for segment in xpath.split("/")[1:-1]:
            ancestor = re.sub(r"\[\d+\]$", "", segment).lower()
            if ancestor in container_tags:
                hierarchy.append(ancestor)
        attrs = {
            "id": getattr(element, "id", None),
            "class": getattr(element, "class_name", None),
            "href": getattr(element, "href", None),
            "aria_label": getattr(element, "aria_label", None),
            "role": role,
            "title": locator.get("title"),
            "alt": locator.get("alt"),
            "placeholder": getattr(element, "placeholder", None),
        }
        targets.append(
            {
                "tag": tag,
                "text": " ".join((getattr(element, "text", "") or "").split())[:120],
                "xpath": xpath,
                "hierarchy": hierarchy,
                "attributes": {key: value for key, value in attrs.items() if value},
                "semantic_locator": locator or None,
            }
        )
        if len(targets) >= limit:
            break
    return targets


def rerank_text(url: str, names: list[str], page_identity=None) -> str:
    """Compact identity-first candidate text used after page retrieval."""
    identity = _identity_dict(page_identity)
    joined = " / ".join(names[:80])
    return (
        f"페이지 URL: {url}\n"
        f"페이지 제목: {identity.get('title') or ''}\n"
        f"현재 선택된 메뉴: {' / '.join(identity.get('active_navigation') or [])}\n"
        f"주요 제목: {' / '.join(identity.get('headings') or [])}\n"
        f"주요 콘텐츠: {' / '.join(identity.get('main_content') or [])}\n"
        f"페이지에서 가능한 행동: {joined}"
    )


async def summarize(url: str, elements, page_identity=None) -> str:
    """페이지 요약 1회 LLM 호출. 실패 시 fallback (URL+가장 긴 텍스트 몇 개)."""
    identity = _identity_dict(page_identity)
    if not elements and not any(identity.values()):
        # 빈 페이지는 URL 자체만으로 임베딩
        return f"페이지: {url} (인터랙션 요소 없음)"

    user_msg = _format_elements(url, elements, page_identity)
    try:
        response = await _openai().chat.completions.create(
            model=settings.summary_model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_msg},
            ],
            temperature=0.0,
        )
    except Exception:
        return _fallback_summary(url, elements, page_identity)

    usage = getattr(response, "usage", None)
    if usage is not None:
        metrics.add_chat(
            getattr(usage, "prompt_tokens", 0) or 0,
            getattr(usage, "completion_tokens", 0) or 0,
        )

    text = (response.choices[0].message.content or "").strip()
    return text or _fallback_summary(url, elements, page_identity)


def _fallback_summary(url: str, elements, page_identity=None) -> str:
    identity = _identity_dict(page_identity)
    bag: list[str] = []
    for value in (
        identity.get("title"),
        *(identity.get("active_navigation") or []),
        *(identity.get("headings") or []),
        *(identity.get("main_content") or []),
    ):
        text = " ".join(str(value or "").split()).strip()
        if text and text not in bag:
            bag.append(text)
    for e in elements[:30]:
        t = (getattr(e, "text", "") or "").strip()
        a = (getattr(e, "aria_label", "") or "").strip()
        if t:
            bag.append(t)
        if a and a != t:
            bag.append(a)
    if not bag:
        return f"페이지: {url}"
    return f"{url} — " + " / ".join(bag[:20])


async def describe(url: str, elements) -> str:
    """page-explain 응답용. summarize 와 다른 프롬프트 (검색용 동의어 나열 X, 평서체).

    /navigate page_explain 분기에서 사용자에게 직접 보여줄 한국어 설명을 만든다.
    summarize 는 임베딩 검색 매칭 표현을 강제하기 때문에 그 결과를 그대로 사용자에게
    보여주면 "~하고 싶어" 류 동어반복이 발생.
    """
    if not elements:
        return f"이 페이지에는 상호작용 가능한 요소가 보이지 않습니다 ({url})."

    user_msg = _format_elements(url, elements)
    try:
        response = await _openai().chat.completions.create(
            model=settings.summary_model,
            messages=[
                {"role": "system", "content": DESCRIBE_PROMPT},
                {"role": "user", "content": user_msg},
            ],
            temperature=0.0,
        )
    except Exception:
        return _fallback_describe(url, elements)

    usage = getattr(response, "usage", None)
    if usage is not None:
        metrics.add_chat(
            getattr(usage, "prompt_tokens", 0) or 0,
            getattr(usage, "completion_tokens", 0) or 0,
        )

    text = (response.choices[0].message.content or "").strip()
    return text or _fallback_describe(url, elements)


def _fallback_describe(url: str, elements) -> str:
    bag: list[str] = []
    for e in elements[:10]:
        t = (getattr(e, "text", "") or "").strip()
        if t and len(t) <= 30:
            bag.append(t)
    if not bag:
        return f"{url} 페이지입니다."
    return f"{url} 페이지입니다. 주요 요소: " + ", ".join(bag[:6]) + "."
