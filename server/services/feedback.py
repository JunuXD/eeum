"""POST /navigate/feedback — 검증된 성공 사례를 few-shot 코퍼스로 적재하는 루프.

/navigate 가 응답을 내보낼 때 register() 로 pending 레코드를 남기고 (in-memory,
TTL 30분), 클라이언트가 실행 완료 후 결과를 POST 하면 apply() 가 성공 판정 후
navigate_few_shot 에 (query → target) 사례를 적재한다.

엣지 실행 통계는 여기서 다루지 않는다 — 클라이언트가 hop 마다
/dom/transition/result 로 직접 기록 (graph.record_transition_result).

성공 판정 (AND 조합 — 나쁜 예시 1개가 retrieval 을 오염시키므로 엄격하게):
  completed (에러/중단 없이 끝) AND 도착 URL 일치 (또는 👍) AND not abandoned
👎 가 나중에 오면 기적재 사례 철회. abandoned (사용자가 안내 중 포기) 는
경로 고장이 아니므로 코퍼스 적재만 막는다.
"""
from __future__ import annotations

import time
import uuid
from urllib.parse import urlparse

from services import navigate_few_shot


_PENDING: dict[str, dict] = {}
_TTL_SECONDS = 30 * 60
_MAX_PENDING = 500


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


def register(
    *,
    session_id: str,
    query: str,
    resolution: str,
    target_url: str,
    nav_path: list,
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
        "nav_summary": [s.model_dump(exclude_none=True) for s in nav_path],
        "exec_success": None,  # 실행 피드백 수신 전
        "url_match": False,
        "stored": False,
    }
    return navigation_id


def apply(
    *,
    navigation_id: str,
    completed: bool | None,
    final_url: str | None,
    abandoned: bool,
    rating: str | None,
) -> dict:
    """피드백 1건 처리. 실행 피드백과 👍/👎 단독 피드백 모두 이 함수로 들어온다."""
    _evict()
    pending = _PENDING.get(navigation_id)
    if pending is None:
        return {"known": False, "outcome": "unknown", "example_stored": False}

    if completed is not None:
        pending["exec_success"] = completed and not abandoned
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

    example_stored = pending["stored"]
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

    return {"known": True, "outcome": outcome, "example_stored": example_stored}


def reset_cache() -> None:
    """테스트용 — pending 전체 비움."""
    _PENDING.clear()
