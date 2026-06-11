"""/navigate 성공 사례 (query → resolution) 코퍼스 — 자가 개선 RAG.

few_shot.py (/plan 용) 와 같은 retrieval 패턴이지만 레코드 형식이 다르고
(피드백 루프가 자동 적재하므로) 쓰기 API 가 있다. 적재는 feedback.apply 가
"전 step 성공 AND (도착 URL 일치 OR 👍)" 기준을 통과한 건만 호출.

레코드: {"navigation_id", "query", "target_url", "resolution", "navigation_path"}
"""
from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path

from core.config import settings
from services import embedding


_PATH = (
    Path(settings.navigate_few_shot_path)
    if settings.navigate_few_shot_path
    else Path(__file__).parent / "navigate_few_shot.jsonl"
)
_examples: list[dict] | None = None
_vectors: list[list[float]] | None = None
_load_lock = asyncio.Lock()

MIN_SCORE = 0.45  # /plan 보다 query 가 짧아 노이즈 컷을 약간 높게
MAX_EXAMPLES = 500  # 적재 상한 — 오래된 것부터 밀어냄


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


def _read_all() -> list[dict]:
    if not _PATH.exists():
        return []
    out: list[dict] = []
    for line in _PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _write_all(examples: list[dict]) -> None:
    _PATH.parent.mkdir(parents=True, exist_ok=True)
    _PATH.write_text(
        "".join(json.dumps(ex, ensure_ascii=False) + "\n" for ex in examples),
        encoding="utf-8",
    )


async def _ensure_loaded() -> None:
    global _examples, _vectors
    if _examples is not None:
        return
    async with _load_lock:
        if _examples is not None:
            return
        parsed = _read_all()
        _examples = parsed
        _vectors = (
            await embedding.embed([ex.get("query", "") for ex in parsed])
            if parsed
            else []
        )


async def retrieve(query: str, top_k: int = 3) -> list[dict]:
    await _ensure_loaded()
    if not _examples:
        return []
    q_vec = await embedding.embed_one(query)
    scored = [
        (ex, _cosine(q_vec, v)) for ex, v in zip(_examples, _vectors or [])
    ]
    scored.sort(key=lambda t: t[1], reverse=True)
    return [ex for ex, score in scored[:top_k] if score >= MIN_SCORE]


def format_block(examples: list[dict]) -> str:
    if not examples:
        return ""
    lines = [
        "━━━ [과거 성공 사례 — 실행 피드백으로 검증된 (query → resolution)] ━━━",
        "(다른 세션의 기록이므로 xpath 를 그대로 복사하지 말 것 — target_url 선택과 "
        "resolution/경로 구조 판단의 참고용)",
    ]
    for ex in examples:
        lines.append(f"요청: {ex.get('query', '')}")
        lines.append(f"도착: {ex.get('target_url', '')} ({ex.get('resolution', '')})")
        lines.append(
            f"경로: {json.dumps(ex.get('navigation_path', []), ensure_ascii=False)}"
        )
        lines.append("")
    return "\n".join(lines).rstrip()


def add_example(record: dict) -> bool:
    """검증 통과한 사례 1건 append. (query, target_url) 중복이면 skip. 적재 여부 반환."""
    examples = _read_all()
    key = (record.get("query", ""), record.get("target_url", ""))
    if any(
        (ex.get("query", ""), ex.get("target_url", "")) == key for ex in examples
    ):
        return False
    examples.append(record)
    if len(examples) > MAX_EXAMPLES:
        examples = examples[-MAX_EXAMPLES:]
    _write_all(examples)
    reset_cache()
    return True


def remove_example(navigation_id: str) -> bool:
    """👎 피드백으로 이미 적재된 사례 철회. 제거 여부 반환."""
    examples = _read_all()
    kept = [ex for ex in examples if ex.get("navigation_id") != navigation_id]
    if len(kept) == len(examples):
        return False
    _write_all(kept)
    reset_cache()
    return True


def reset_cache() -> None:
    global _examples, _vectors
    _examples = None
    _vectors = None
