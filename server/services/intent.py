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
- ambiguous: 아래 중 하나면 true.
  · 지시 대명사뿐 ("그거", "위에 거", "저기") — 무엇을 가리키는지 페이지만으로 알 수 없음
  · 단어 하나로 의미 광범위 ("결제", "주문") — 페이지 이동 / 정보 확인 / 버튼 클릭 중 무엇인지 불명
  · 사이트가 여럿 후보일 때 ("쇼핑몰에서 주문 내역" — 어느 쇼핑몰?)
  · 동작이 빠진 단순 명사 ("로그인" — 로그인 페이지로 가? 로그인 상태 확인?)
- clarifying_question: ambiguous=true 일 때만 작성. 사용자에게 친근하게 한 줄로 묻는다. 예: "어떤 사이트의 결제를 말씀하시나요?", "구체적으로 어떤 요소를 클릭하고 싶으신가요?"
- ambiguous=true 여도 keyword 는 가능한 만큼 뽑아둔다 (다음에 사용자가 보강할 가능성).

예시:
"네이버 로그인 버튼 찾아줘" → {"keyword": "로그인", "site_hint": "naver.com", "value": null, "ambiguous": false, "clarifying_question": null}
"결제 플랜 변경하고 싶어" → {"keyword": "플랜 변경", "site_hint": null, "value": null, "ambiguous": false, "clarifying_question": null}
"쿠팡에서 무선 마우스 검색해줘" → {"keyword": "검색", "site_hint": "coupang.com", "value": "무선 마우스", "ambiguous": false, "clarifying_question": null}
"그거 눌러줘" → {"keyword": "", "site_hint": null, "value": null, "ambiguous": true, "clarifying_question": "어떤 요소를 클릭하고 싶으신가요? 페이지에 있는 버튼이나 링크 이름을 알려주세요."}
"결제" → {"keyword": "결제", "site_hint": null, "value": null, "ambiguous": true, "clarifying_question": "결제 페이지로 이동하고 싶으신가요, 결제 정보를 확인하고 싶으신가요, 아니면 결제 버튼을 누르고 싶으신가요?"}
"쇼핑몰에서 주문 내역 보여줘" → {"keyword": "주문 내역", "site_hint": null, "value": null, "ambiguous": true, "clarifying_question": "어느 쇼핑몰의 주문 내역을 보여드릴까요? (예: 쿠팡, 네이버, 11번가)"}
"""


async def extract(query: str) -> dict[str, Any]:
    response = await _openai().chat.completions.create(
        model=settings.chat_model,
        messages=[
            {"role": "system", "content": INTENT_PROMPT},
            {"role": "user", "content": query},
        ],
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
