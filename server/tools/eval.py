"""길찾기 자동 평가 — eval_cases.json 의 케이스를 /navigate 에 돌려 정확도 채점.

정답 기준:
  - expect_url_contains (str | list): target_element.url 에 (하나라도) 포함되면 정답.
  - expect_resolution (str): resolution 이 일치하면 정답 (모호 질의의 needs_clarification 등).

출발점은 eval_cases.json 의 _start_url (기본 네이버 홈) 의 그래프 노드 state_id.
프롬프트/검색/skip 을 바꾼 뒤 이 스크립트만 다시 돌려 점수를 비교한다 (재크롤 불필요 —
단, 요약을 바꿨으면 해당 페이지를 --force 재크롤해 요약을 갱신해야 반영됨).

사용:
  cd server
  python -m tools.eval
  python -m tools.eval --server http://localhost:8000 --verbose
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from collections import defaultdict
from pathlib import Path

_CASES = Path(__file__).parent / "eval_cases.json"


def _post(server: str, body: dict) -> dict:
    req = urllib.request.Request(
        f"{server.rstrip('/')}/navigate",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def _is_correct(case: dict, resp: dict) -> tuple[bool, str]:
    target = (resp.get("target_element") or {}).get("url") or ""
    res = resp.get("resolution") or ""
    if "expect_resolution" in case:
        ok = res == case["expect_resolution"]
        return ok, f"resolution={res}"
    exp = case.get("expect_url_contains")
    exps = exp if isinstance(exp, list) else [exp]
    ok = any(e in target for e in exps)
    return ok, target[:60] or f"(no target, res={res})"


def main(argv=None):
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    p = argparse.ArgumentParser(description="길찾기 자동 평가")
    p.add_argument("--server", default="http://localhost:8000")
    p.add_argument("--verbose", action="store_true", help="정답도 모두 출력")
    args = p.parse_args(argv)

    data = json.loads(_CASES.read_text(encoding="utf-8"))
    cases = data["cases"]
    start_url = data.get("_start_url", "https://www.naver.com/")
    # 가짜 해시 + 진짜 URL → 서버 resolve_start 의 URL 폴백이 실제 홈 노드를 찾음.
    # (라이브 해시 불일치 = 실사용자가 겪는 경로와 동일하므로 더 현실적인 평가)
    start_sid = f"{start_url}|{'0' * 32}"

    total = len(cases)
    correct = 0
    by_cat: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # cat -> [correct, total]
    wrong: list[str] = []

    for c in cases:
        c_start = c.get("start_url", start_url)  # 케이스별 출발점 override (정부24 등)
        c_sid = f"{c_start}|{'0' * 32}"
        body = {"query": c["query"], "current_url": c_start, "current_state_id": c_sid}
        try:
            resp = _post(args.server, body)
        except Exception as e:
            wrong.append(f"  ✗ {c['query']!r} → 요청 실패: {e}")
            by_cat[c.get("category", "?")][1] += 1
            continue
        ok, got = _is_correct(c, resp)
        cat = c.get("category", "?")
        by_cat[cat][1] += 1
        if ok:
            correct += 1
            by_cat[cat][0] += 1
            if args.verbose:
                print(f"  ✅ {c['query']:24} → {got}")
        else:
            exp = c.get("expect_resolution") or c.get("expect_url_contains")
            wrong.append(f"  ❌ {c['query']:24} → {got}\n        (기대: {exp})")

    print("\n" + "=" * 62)
    print(f"  정확도: {correct}/{total}  ({correct / total * 100:.0f}%)")
    print("=" * 62)
    print("  카테고리별:")
    for cat, (cc, ct) in sorted(by_cat.items()):
        print(f"    {cat:14} {cc}/{ct}")
    if wrong:
        print("\n  오답:")
        for w in wrong:
            print(w)


if __name__ == "__main__":
    main()
