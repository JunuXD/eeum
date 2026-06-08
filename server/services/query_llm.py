"""POST /navigate 의 최종 결정 단계 — LLM 한 번 호출.

DB(Qdrant top-K 후보 + Neo4j 그래프 경로 후보 + site_rules / official_site 매칭)
이 만들어준 컨텍스트를 LLM 에 주고, 최종 target 선택과 navigation_path 작성을
맡긴다. 결정적 로직은 LLM 호출이 실패했을 때만 fallback 으로 사용.

LLM 의 출력은 JSON 한 덩어리. 환각을 줄이기 위해:
  - target 은 후보 리스트의 인덱스로만 고르도록 강제
  - navigation_path 의 click(_text) xpath/text 는 graph hops 또는 현재 페이지
    elements 의 값에서만 골라쓰도록 prompt 에 명시 (자유 작문 금지)
"""
from __future__ import annotations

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


SYSTEM_PROMPT = """너는 사용자의 자연어 요청을 받아 웹 페이지 탐색 경로를 만드는 결정자다.
반드시 JSON 한 덩어리로만 응답한다.

후보 (candidates) 는 **페이지(state) 단위**다. 각 후보는 URL + 페이지 요약(summary)
+ auth 메타로 구성되고, 특정 element 정보는 들어있지 않다. 페이지 내부의 click 액션이
필요하면, 현재 페이지(current_page.elements) 또는 graph_hops 의 trigger 값에서만
xpath/text 를 가져와야 한다.

응답 스키마:
{
  "target_index": <후보 리스트의 0-based 인덱스>,
  "navigation_path": [
    {"type": "navigate", "url": "..."},
    {"type": "click", "xpath": "..."},
    {"type": "click_text", "text": "..."},
    {"type": "type", "xpath": "...", "value": "..."},
    {"type": "select", "xpath": "...", "value": "..."},
    {"type": "wait_for_user", "instruction": "..."}
  ],
  "reasoning": "<한국어 1~2문장>",
  "resolution": "same_page" | "graph_path" | "find_link" | "direct_navigate" | "official_lookup",
  "notice": "<로그인 필요 등 사용자에게 보여줄 한 줄, 없으면 null>"
}

규칙:
- target_index 는 반드시 주어진 후보 인덱스 중 하나. 후보가 비어있고 fallback_url 만
  있으면 target_index 는 -1 로 두고 navigation_path 에 navigate(fallback_url) 한 개만.
- **same_page**: target 의 state_id 가 current_state_id 와 같으면, current_page.elements
  에서 사용자 요청에 가장 잘 맞는 인터랙션 요소를 골라 click 또는 click_text 액션을
  navigation_path 에 1개 넣어라. text 가 짧고 고유하면 click_text 우선, 아니면
  click(xpath). element 의 값 그대로 사용 (자유 작문 금지).
- **graph_path**: 제공된 graph_hops 의 trigger_text 우선, 없으면 trigger_xpath,
  둘 다 없으면 navigate(to_url). graph_hops 가 target.url 까지 이어질 때만 사용.
- **find_link**: graph_hops 가 비었거나 target 까지 안 이어지지만, 현재 페이지
  elements 중 target_url 호스트 향한 a[href] 가 있으면 그 element 의 text 로
  click_text. text 가 비면 xpath 로 click.
- **direct_navigate**: 인덱스/그래프/링크 정보 부족 — 단순 navigate(target_url) 한 번.
- **official_lookup**: Wikidata 등 외부에서 찾은 호스트로 navigate. fallback_url 사용.
- value 가 컨텍스트에 주어졌고 target 페이지가 form 입력/검색 의도면 navigation_path
  끝에 type 액션 추가. 단 xpath 는 current_page.elements 에서만 (도착 페이지 element 는
  아직 모르므로, 도착 후 처리를 위한 wait_for_user 도 한 옵션).
- 후보의 auth_meta.requires_auth=true 면 notice 에 로그인 필요 안내. navigation_path
  끝에 wait_for_user 액션을 끼워서 사용자가 로그인 마칠 시간 확보.
- 후보의 auth_meta.is_login_page=true 면 notice 에 "로그인 페이지로 이동" 안내.
  wait_for_user 는 끼우지 않음.
- **xpath / text 는 절대 자유 작문 금지.** 반드시 graph_hops 또는
  current_page.elements 의 값에서만 골라 쓴다.
- 후보 점수(score) 보다 사용자 의도 적합성을 우선. 동점이면 점수 높은 쪽.
- 사용자가 특정 주제를 콕 집으면 그 주제만 다루는 구체 페이지를 우선하고, 여러 주제를
  모은 종합/목록 페이지는 사용자가 "종합/전체/속보" 를 원할 때만 골라라.
- 응답은 영어/한자/이모지 섞지 않은 깔끔한 한국어.
"""


def _candidate_block(cand: dict, i: int) -> str:
    summary = (cand.get("summary") or "").strip().replace("\n", " ")[:240]
    score = cand.get("rerank_score", cand.get("score"))
    meta_parts = []
    if cand.get("is_login_page"):
        meta_parts.append("login_page")
    if cand.get("requires_auth"):
        meta_parts.append("requires_auth")
    meta_str = f" [{','.join(meta_parts)}]" if meta_parts else ""
    score_str = f"{score:.3f}" if isinstance(score, (int, float)) else "-"
    return (
        f"[{i}] score={score_str} state_id={cand.get('state_id','')} "
        f"url={cand.get('url','')}{meta_str}\n      summary={summary!r}"
    )


def _hops_block(hops: list[dict] | None) -> str:
    if not hops:
        return "(graph 경로 없음)"
    lines = []
    for i, h in enumerate(hops):
        lines.append(
            f"  hop {i}: from {h.get('from_url')} → to {h.get('to_url')} "
            f"trigger_text={h.get('trigger_text')!r} trigger_xpath={h.get('trigger_xpath')!r}"
        )
    return "\n".join(lines)


def _current_elements_block(elements, limit: int = 30) -> str:
    if not elements:
        return "(없음)"
    lines = []
    for e in elements[:limit]:
        text = (getattr(e, "text", "") or "").strip().replace("\n", " ")[:40]
        href = getattr(e, "href", "") or ""
        aria = getattr(e, "aria_label", "") or ""
        lines.append(
            f"  - {getattr(e,'tag','?')} xpath={getattr(e,'xpath','')} "
            f"text={text!r} aria={aria!r} href={href}"
        )
    if len(elements) > limit:
        lines.append(f"  ... +{len(elements) - limit}개 생략")
    return "\n".join(lines)


async def decide(
    *,
    query: str,
    keyword: str,
    value: str | None,
    site_hint: str | None,
    candidates: list[dict],
    graph_hops: list[dict] | None,
    current_url: str | None,
    current_state_id: str | None,
    current_elements,
    direct_url: str | None,
    used_direct: bool,
    used_official: bool,
) -> dict[str, Any]:
    """LLM 한테 final decision 위임. 실패 시 caller 가 결정적 fallback 으로 가도록 예외 raise."""

    cand_block = (
        "\n".join(_candidate_block(c, i) for i, c in enumerate(candidates))
        if candidates
        else "(후보 없음)"
    )
    ctx = (
        f"사용자 요청: {query}\n"
        f"의도 핵심 keyword: {keyword}\n"
        f"의도 site_hint: {site_hint}\n"
        f"의도 value (form-input 용): {value}\n"
        f"현재 URL: {current_url}\n"
        f"현재 state_id: {current_state_id}\n"
        f"외부 fallback_url (site_rules direct / Wikidata): {direct_url} "
        f"(used_direct={used_direct}, used_official={used_official})\n\n"
        f"후보 페이지 (Qdrant top-K + rule re-rank, state 단위):\n{cand_block}\n\n"
        f"graph hops (top 후보로 가는 경로, 있으면 그대로 사용):\n{_hops_block(graph_hops)}\n\n"
        f"현재 페이지 인터랙션 요소 (find_link 용):\n"
        f"{_current_elements_block(current_elements)}"
    )

    response = await _openai().chat.completions.create(
        model=settings.chat_model,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": ctx},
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
    data = json.loads(text)  # JSONDecodeError 면 caller 에서 잡고 fallback
    return data
