import json
from typing import Any

from openai import AsyncOpenAI

from core.config import settings
from services import metrics


_client: AsyncOpenAI | None = None


def _openai() -> AsyncOpenAI:
    global _client
    if _client is None:
        _client = AsyncOpenAI(api_key=settings.openai_api_key)
    return _client


INTENT_PROMPT = """사용자의 한국어 자연어 요청에서 핵심 키워드, 사이트 힌트, 입력값을 뽑아라.
요청이 모호해서 어디서 무엇을 해야 할지 결정 못 하겠으면 ambiguous=true 로 두고
clarifying_question 에 사용자에게 다시 물어볼 한 줄을 작성한다.
반드시 JSON 형식으로 응답.

응답 스키마:
{
  "keyword": "...",
  "site_hint": "..." | null,
  "value": "..." | null,
  "ambiguous": true | false,
  "clarifying_question": "..." | null
}

규칙:
- keyword: 페이지 요소(버튼/링크/입력란 등)와 매칭될 가장 짧은 핵심 문구. "찾아줘"·"보여줘"·"하고싶어"·"으로 가" 같은 군더더기 제거.
- site_hint: 사용자가 특정 사이트를 지정했으면 그 호스트(예: "naver.com", "coupang.com"). 일반 표현이면 null.
- value: 사용자가 입력란·검색창에 적으려는 값. 검색/입력 의도가 명확할 때만. 일반 탐색 요청이면 null.
- ambiguous: 아래 중 하나면 true. (기본은 false — 웬만하면 모호로 처리하지 마라)
  · 지시 대명사뿐 ("그거", "위에 거", "저기") — 무엇을 가리키는지 페이지만으로 알 수 없음
  · 의미가 정말 광범위하고 동작도 불명 ("결제" 단독) — 페이지 이동/정보 확인/버튼 클릭 중 무엇인지 불명
- **다음은 ambiguous=false 다 (중요).** 서비스·카테고리가 명확하면 구체적 대상이 없어도
  그 서비스 입구로 안내하면 되므로 모호가 아니다:
  · "기부하고싶어", "자원봉사 하고싶어" → 기부/봉사 서비스로 (어느 단체인지 안 물어도 됨)
  · "클립 영상 보고싶어", "스포츠 중계 보기", "뉴스 보고싶어" → 해당 서비스/섹션으로
  · "로그인", "검색", "날씨" 같은 명확한 기능 단어 → 그 기능 페이지로
  구체적 항목 선택은 사용자가 도착 후 하면 된다. 입구만 찾아주면 충분.
- clarifying_question: ambiguous=true 일 때만 작성. 사용자에게 친근하게 한 줄로 묻는다. 예: "어떤 사이트의 결제를 말씀하시나요?", "구체적으로 어떤 요소를 클릭하고 싶으신가요?"
- ambiguous=true 여도 keyword 는 가능한 만큼 뽑아둔다 (다음에 사용자가 보강할 가능성).

대화 맥락 활용 (이전 1~2턴이 같이 주어질 때):
- 직전 어시스턴트 메시지가 clarifying_question 이고 현재 사용자 메시지가 그 답이면, 둘을 합쳐 의도를 명확하게 만든다. 예: 직전 봇 "어느 쇼핑몰?" + 사용자 "쿠팡" → 직전 사용자 요청이 "주문 내역" 이었으면 {keyword: "주문 내역", site_hint: "coupang.com", ambiguous: false}.
- 직전 사용자 요청이 모호했고 현재 메시지가 그 보강이면 합쳐서 ambiguous=false 로. 두 메시지 합쳐도 여전히 모호하면 ambiguous=true 유지.
- 현재 메시지가 새 주제로 명확히 전환되면 (예: "다른 사이트로 가자", "이전 건 취소") 직전 맥락 무시.

현재 페이지 URL 활용 (user 메시지 앞에 "현재 페이지: <url>" 가 같이 주어질 때):
- 사용자가 사이트를 명시하지 않았지만 query 가 현재 페이지의 도메인과 자연스럽게 연결되면 site_hint 를 현재 도메인으로 채운다.
  예: 현재 "https://www.coupang.com/..." + 사용자 "주문 내역" → site_hint="coupang.com", ambiguous=false (사이트 후보 모호 해소).
- 단, 사용자가 명시적으로 다른 사이트를 지정하면 (예: "네이버 메일") 현재 URL 무시하고 그 사이트로.
- URL 도메인이 일반 검색엔진 (google/naver 검색결과 페이지 등) 일 때는 site_hint 로 채택하지 마라 — 사용자가 의도한 목적지가 아닐 가능성.
- URL 로 site_hint 결정해도 query 자체가 본질적으로 모호하면 (지시 대명사뿐, 동작 미정) ambiguous=true 유지.

예시:
"네이버 로그인 버튼 찾아줘" → {"keyword": "로그인", "site_hint": "naver.com", "value": null, "ambiguous": false, "clarifying_question": null}
"결제 플랜 변경하고 싶어" → {"keyword": "플랜 변경", "site_hint": null, "value": null, "ambiguous": false, "clarifying_question": null}
"쿠팡에서 무선 마우스 검색해줘" → {"keyword": "검색", "site_hint": "coupang.com", "value": "무선 마우스", "ambiguous": false, "clarifying_question": null}
"그거 눌러줘" → {"keyword": "", "site_hint": null, "value": null, "ambiguous": true, "clarifying_question": "어떤 요소를 클릭하고 싶으신가요? 페이지에 있는 버튼이나 링크 이름을 알려주세요."}
"결제" → {"keyword": "결제", "site_hint": null, "value": null, "ambiguous": true, "clarifying_question": "결제 페이지로 이동하고 싶으신가요, 결제 정보를 확인하고 싶으신가요, 아니면 결제 버튼을 누르고 싶으신가요?"}
"쇼핑몰에서 주문 내역 보여줘" → {"keyword": "주문 내역", "site_hint": null, "value": null, "ambiguous": true, "clarifying_question": "어느 쇼핑몰의 주문 내역을 보여드릴까요? (예: 쿠팡, 네이버, 11번가)"}

[맥락 예시] 직전 turn 이 다음과 같을 때:
  user: "쇼핑몰에서 주문 내역 보여줘"
  assistant: "어느 쇼핑몰의 주문 내역을 보여드릴까요? (예: 쿠팡, 네이버, 11번가)"
현재 user: "쿠팡" → {"keyword": "주문 내역", "site_hint": "coupang.com", "value": null, "ambiguous": false, "clarifying_question": null}
"""


async def extract(
    query: str,
    history: list[dict] | None = None,
    current_url: str | None = None,
) -> dict[str, Any]:
    """history 가 주어지면 이전 1~2턴 (user/assistant) 을 같이 LLM 에 넣어 맥락 해석.

    이전 봇이 던진 clarifying_question 에 대한 사용자 답을 합쳐 의도를 결정하는
    flow 에서 유용. history 는 시간순 list[{role, content}]. user/assistant 만 채택,
    그 외(role=action/wait/complete/error) 는 필터.

    current_url 이 주어지면 사용자 메시지 앞에 "현재 페이지: <url>" 한 줄을 prepend.
    사이트가 query 에 안 적혀 있어도 도메인 추론에 도움.
    """
    messages: list[dict] = [{"role": "system", "content": INTENT_PROMPT}]
    if history:
        for m in history:
            role = m.get("role")
            content = (m.get("content") or "").strip()
            if not content:
                continue
            if role in ("user", "assistant"):
                messages.append({"role": role, "content": content})
    user_content = (
        f"현재 페이지: {current_url}\n요청: {query}"
        if current_url
        else query
    )
    messages.append({"role": "user", "content": user_content})

    response = await _openai().chat.completions.create(
        model=settings.chat_model,
        messages=messages,
        response_format={"type": "json_object"},
        temperature=0.0,
    )
    usage = getattr(response, "usage", None)
    if usage is not None:
        metrics.add_chat(
            getattr(usage, "prompt_tokens", 0) or 0,
            getattr(usage, "completion_tokens", 0) or 0,
        )
    text = response.choices[0].message.content or "{}"
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {
            "keyword": query,
            "site_hint": None,
            "value": None,
            "ambiguous": False,
            "clarifying_question": None,
        }
    keyword = data.get("keyword")
    if not isinstance(keyword, str):
        keyword = query
    site_hint = data.get("site_hint")
    if not isinstance(site_hint, str) or not site_hint.strip():
        site_hint = None
    value = data.get("value")
    if not isinstance(value, str) or not value.strip():
        value = None
    ambiguous = bool(data.get("ambiguous"))
    cq = data.get("clarifying_question")
    if not isinstance(cq, str) or not cq.strip():
        cq = None
    # ambiguous 인데 질문이 비면 강제 false (LLM 일관성 깨진 경우)
    if ambiguous and not cq:
        ambiguous = False
    return {
        "keyword": keyword.strip() or query,
        "site_hint": site_hint,
        "value": value.strip() if value else None,
        "ambiguous": ambiguous,
        "clarifying_question": cq,
    }
