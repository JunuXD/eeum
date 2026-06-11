"""POST /navigate/feedback — 실행 결과 학습 루프.

/navigate 가 응답을 내보낼 때 register() 로 pending 레코드를 남기고 (in-memory,
TTL 30분), 클라이언트가 nav_path 실행 후 step 결과를 POST 하면 apply() 가:

  1. step ↔ graph hop 매핑으로 엣지별 success/fail 카운터 갱신 (가중 경로 탐색 입력)
  2. 성공 판정 — 신호 계층:
       엣지 카운터: step 단위 ok/fail 이면 충분 (집계라 노이즈 허용)
       RAG 코퍼스: 전 step ok AND 도착 URL 일치 (또는 👍) AND not abandoned
                   — few-shot 은 나쁜 예시 1개가 retrieval 을 오염시키므로 AND 조합
  3. 통과 시 navigate_few_shot 에 (query → resolution) 사례 적재. 👎 가 나중에
     오면 철회.

abandoned (await_click 에서 사용자가 클릭 안 함) 는 엣지 fail 로 치지 않는다 —
사용자 선택이지 경로 고장이 아님. 코퍼스 적재만 막는다.
"""
from __future__ import annotations

import time
import uuid
from urllib.parse import urlparse

from services import graph, navigate_few_shot


_PENDING: dict[str, dict] = {}
_TTL_SECONDS = 30 * 60
_MAX_PENDING = 500

# nav step 과 graph hop 을 잇는 매핑 대상 액션 타입
_CLICK_TYPES = {"click", "click_text", "await_click", "await_click_text"}


def _norm_url(url: str | None) -> tuple[str, str]:
    """(host, path) — 도착 검증용. 스킴/쿼리/트레일링 슬래시 무시."""
    if not url:
        return ("", "")
    try:
        p = urlparse(url)
    except Exception:
        return ("", "")
    return ((p.hostname or "").lower(), (p.path or "").rstrip("/"))


def _evict() -> None:
    now = time.monotonic()
    expired = [k for k, v in _PENDING.items() if now - v["ts"] > _TTL_SECONDS]
    for k in expired:
        del _PENDING[k]
    while len(_PENDING) > _MAX_PENDING:
        del _PENDING[next(iter(_PENDING))]


def _map_steps_to_edges(nav_path: list, graph_hops: list[dict]) -> dict[int, tuple[str, str]]:
    """step index → (from_state_id, to_state_id). 순서 보존 greedy 매칭.

    LLM 이 hop 사이에 type/wait_for_user 등을 끼워도 click/navigate 가 hop 순서대로
    나오는 한 매핑된다. trigger 와 안 맞는 step 은 건너뜀 (엣지 귀속 없음).
    """
    mapping: dict[int, tuple[str, str]] = {}
    j = 0
    for i, step in enumerate(nav_path):
        if j >= len(graph_hops):
            break
        hop = graph_hops[j]
        if not hop.get("from_state_id") or not hop.get("to_state_id"):
            j += 1
            continue
        t = getattr(step, "type", None)
        matched = False
        if t in _CLICK_TYPES:
            xpath = getattr(step, "xpath", None)
            text = getattr(step, "text", None)
            matched = bool(
                (xpath and xpath == hop.get("trigger_xpath"))
                or (text and text == hop.get("trigger_text"))
            )
        elif t == "navigate":
            matched = _norm_url(getattr(step, "url", None)) == _norm_url(
                hop.get("to_url")
            )
        if matched:
            mapping[i] = (hop["from_state_id"], hop["to_state_id"])
            j += 1
    return mapping


def register(
    *,
    session_id: str,
    query: str,
    resolution: str,
    target_url: str,
    nav_path: list,
    graph_hops: list[dict],
) -> str:
    """/navigate 응답 직전 호출. navigation_id 발급 + pending 적재."""
    _evict()
    navigation_id = uuid.uuid4().hex
    _PENDING[navigation_id] = {
        "ts": time.monotonic(),
        "session_id": session_id,
        "query": query,
        "resolution": resolution,
        "target_url": target_url,
        "edge_map": _map_steps_to_edges(nav_path, graph_hops),
        "nav_summary": [
            s.model_dump(exclude_none=True) for s in nav_path
        ],
        "exec_success": None,  # 실행 피드백 수신 전
        "url_match": False,
        "stored": False,
    }
    return navigation_id


async def apply(
    *,
    navigation_id: str,
    steps: list,  # [{index, status}] — NavFeedbackStep
    final_url: str | None,
    abandoned: bool,
    rating: str | None,
) -> dict:
    """피드백 1건 처리. 실행 피드백과 👍/👎 단독 피드백 모두 이 함수로 들어온다."""
    _evict()
    pending = _PENDING.get(navigation_id)
    if pending is None:
        return {"known": False, "outcome": "unknown", "edges_recorded": 0,
                "example_stored": False}

    # ── 1) 엣지 카운터 — step 단위 ok/fail 만 반영 (skipped/abandoned 는 중립)
    edges_recorded = 0
    edge_map: dict[int, tuple[str, str]] = pending["edge_map"]
    for st in steps:
        edge = edge_map.get(st.index)
        if edge is None or st.status == "skipped":
            continue
        if await graph.record_edge_result(edge[0], edge[1], st.status == "ok"):
            edges_recorded += 1

    # ── 2) 성공 판정
    if steps:
        all_ok = all(st.status == "ok" for st in steps)
        pending["exec_success"] = all_ok and not abandoned
        if final_url:
            target = _norm_url(pending["target_url"])
            final = _norm_url(final_url)
            # same_page 는 이동이 없으므로 host 일치만 요구
            pending["url_match"] = (
                target == final
                if pending["resolution"] != "same_page"
                else bool(target[0]) and target[0] == final[0]
            )
    if abandoned:
        pending["exec_success"] = False

    exec_success = pending["exec_success"]
    if rating == "down" or exec_success is False:
        outcome = "fail"
    elif exec_success and (pending["url_match"] or rating == "up"):
        outcome = "success"
    else:
        outcome = "partial"  # 실행은 됐지만 도착 검증/명시 피드백 없음 → 코퍼스 보류

    # ── 3) RAG 코퍼스 적재/철회 — 높은 기준 (AND 조합) 만 통과
    example_stored = pending["stored"]
    # same_page (nav_path=[]) 도 "이 요청은 이 페이지에서 해결" 자체가 사례 가치 있음
    if outcome == "success" and not pending["stored"]:
        example_stored = navigate_few_shot.add_example(
            {
                "navigation_id": navigation_id,
                "query": pending["query"],
                "target_url": pending["target_url"],
                "resolution": pending["resolution"],
                "navigation_path": pending["nav_summary"],
            }
        )
        pending["stored"] = example_stored
    elif rating == "down" and pending["stored"]:
        navigate_few_shot.remove_example(navigation_id)
        pending["stored"] = False
        example_stored = False

    return {
        "known": True,
        "outcome": outcome,
        "edges_recorded": edges_recorded,
        "example_stored": example_stored,
    }


def reset_cache() -> None:
    """테스트용 — pending 전체 비움."""
    _PENDING.clear()
