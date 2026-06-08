"""페이지 단위 요약 — Qdrant 임베딩의 입력 텍스트를 만든다.

`/dom/upload` 와 `/navigate` cold-start 양쪽에서 한 번씩 호출. 출력 텍스트가
검색 친화적이어야 vector search 가 잘 동작하므로, 페이지의 주요 기능 + 사용자가
검색할 만한 키워드/동의어를 담도록 prompt 에 명시한다.

길이는 페이지 복잡도에 따라 가변 — 단순한 페이지는 1~2줄, 복잡한 대시보드는
필요한 만큼 (대략 최대 8줄) 길게.
"""
from __future__ import annotations

from openai import AsyncOpenAI

from core.config import settings
from services import metrics


_client: AsyncOpenAI | None = None


def _openai() -> AsyncOpenAI:
    global _client
    if _client is None:
        _client = AsyncOpenAI(api_key=settings.openai_api_key)
    return _client


SYSTEM_PROMPT = """너는 웹페이지의 인터랙션 요소 목록을 받고, 그 페이지를
"한국어 자연어 한 덩어리" 로 요약하는 작업을 한다. 이 요약은 벡터 검색의 입력이
되므로, 사용자가 자연어로 "~ 하고 싶어" 라고 말했을 때 매칭이 잘 되는 표현으로 써라.

규칙:
- 한국어로만 작성. URL/영문 토큰은 의미 있을 때만 포함.
- 페이지가 **단순하면 1~2줄로 짧게** (예: 로그인 폼, 빈 페이지, 단일 검색창).
- 페이지가 **복잡하면 (여러 섹션, CTA 다수, 대시보드 등) 필요한 만큼 충분히 길게**
  써도 좋다. 대략 최대 8줄.
- 포함해야 할 것:
  1) 이 페이지가 무엇인지 한 문장 (예: "쇼핑몰 장바구니 페이지").
  2) 사용자가 여기서 할 수 있는 주요 행동/기능.
  3) 사용자가 자연어로 검색할 만한 핵심 키워드와 흔한 동의어
     (예: "장바구니/카트/cart", "결제/주문하기/checkout").
- **이 페이지의 "주된 정체성" 하나에 집중하라.** 페이지가 단지 메뉴로 링크만 하는
  다른 섹션·카테고리·주제를 나열하지 마라 (예: IT/과학 섹션 페이지 요약에
  "정치·경제·사회·세계"를 나열 금지). 잡다한 키워드 나열은 어떤 질의에나 어중간하게
  매칭돼 검색 오매칭을 유발한다. 그 페이지가 *정말로 다루는* 것만 적어라.
- **요약의 맨 처음에 가장 구체적인 정체성(서비스명/주제명)을 명시하라.** "정부24 민원
  서비스 안내 페이지로...", "OO 서비스 페이지로..." 같은 generic 도입부로 시작하지 마라.
  비슷한 페이지들이 같은 도입부로 시작하면 서로 구분이 안 돼 검색이 엉뚱한 페이지를
  고른다. 예: (X) "정부24 민원 안내 페이지로, 건강보험 자격확인서 발급..."
            (O) "건강보험 자격확인서 발급 페이지. 자격 조회와 증명서 발급, 신청 방법..."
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


def _format_elements(url: str, elements) -> str:
    lines: list[str] = [f"URL: {url}"]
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


async def summarize(url: str, elements, page_text: str | None = None) -> str:
    """페이지 요약 1회 LLM 호출. 실패 시 fallback (URL+가장 긴 텍스트 몇 개).

    page_text: 페이지 제목/헤딩/활성 메뉴 텍스트. 있으면 요약 입력 맨 앞에 넣어
    "이 페이지가 무엇인지"(전입신고/IT섹션 등) 식별력을 높인다.
    """
    if not elements and not page_text:
        # 빈 페이지는 URL 자체만으로 임베딩
        return f"페이지: {url} (인터랙션 요소 없음)"

    user_msg = _format_elements(url, elements)
    if page_text and page_text.strip():
        user_msg = f"[페이지 제목/헤딩] {page_text.strip()[:400]}\n" + user_msg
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
        return _fallback_summary(url, elements)

    usage = getattr(response, "usage", None)
    if usage is not None:
        metrics.add_chat(
            getattr(usage, "prompt_tokens", 0) or 0,
            getattr(usage, "completion_tokens", 0) or 0,
        )

    text = (response.choices[0].message.content or "").strip()
    return text or _fallback_summary(url, elements)


def _fallback_summary(url: str, elements) -> str:
    bag: list[str] = []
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
