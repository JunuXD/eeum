import heapq
import json

from neo4j import AsyncGraphDatabase, AsyncDriver

from core.config import settings


_driver: AsyncDriver | None = None


def _drv() -> AsyncDriver:
    global _driver
    if _driver is None:
        _driver = AsyncGraphDatabase.driver(
            settings.neo4j_uri,
            auth=(settings.neo4j_user, settings.neo4j_password),
        )
    return _driver


async def ensure_constraints() -> None:
    async with _drv().session() as session:
        await session.run(
            "CREATE CONSTRAINT state_id_unique IF NOT EXISTS "
            "FOR (s:State) REQUIRE s.state_id IS UNIQUE"
        )


async def close() -> None:
    global _driver
    if _driver is not None:
        await _driver.close()
        _driver = None


async def state_exists(state_id: str) -> bool:
    async with _drv().session() as session:
        result = await session.run(
            "MATCH (s:State {state_id: $state_id}) RETURN s LIMIT 1",
            state_id=state_id,
        )
        return await result.single() is not None


async def list_states(limit: int = 5000) -> list[dict]:
    async with _drv().session() as session:
        result = await session.run(
            "MATCH (s:State) "
            "WHERE s.url IS NOT NULL "
            "RETURN s.state_id AS state_id, s.url AS url "
            "ORDER BY s.url, s.state_id LIMIT $limit",
            limit=limit,
        )
        return [dict(record) async for record in result]


async def upsert_state(
    state_id: str,
    url: str,
    is_login_page: bool = False,
    requires_auth: bool = False,
) -> None:
    async with _drv().session() as session:
        await session.run(
            "MERGE (s:State {state_id: $state_id}) "
            "SET s.url = $url, "
            "    s.is_login_page = $is_login_page, "
            "    s.requires_auth = $requires_auth",
            state_id=state_id,
            url=url,
            is_login_page=is_login_page,
            requires_auth=requires_auth,
        )


async def add_transition(
    from_state_id: str,
    to_state_id: str,
    action_type: str,
    trigger_key: str,
    semantic_locator: dict,
    xpath_fallback: str | None,
    trigger_text: str | None,
    action_value: str | None = None,
) -> bool:
    if from_state_id == to_state_id:
        return False
    async with _drv().session() as session:
        result = await session.run(
            "MATCH (a:State {state_id: $from_id}), (b:State {state_id: $to_id}) "
            "MERGE (a)-[r:NAVIGATES_TO {trigger_key: $trigger_key}]->(b) "
            "ON CREATE SET r.attempt_count = 0, r.locate_success_count = 0, "
            "              r.action_success_count = 0 "
            "SET r.action_type = $action_type, "
            "    r.semantic_locator_json = $semantic_locator_json, "
            "    r.trigger_xpath = $xpath, r.trigger_text = $text, "
            "    r.action_value = $action_value "
            "RETURN r",
            from_id=from_state_id,
            to_id=to_state_id,
            action_type=action_type,
            trigger_key=trigger_key,
            semantic_locator_json=json.dumps(semantic_locator, ensure_ascii=False),
            xpath=xpath_fallback,
            text=trigger_text,
            action_value=action_value,
        )
        return await result.single() is not None


async def record_transition_result(
    from_state_id: str,
    to_state_id: str,
    trigger_key: str,
    located: bool,
    action_succeeded: bool,
    xpath_fallback: str | None = None,
) -> None:
    async with _drv().session() as session:
        await session.run(
            "MATCH (a:State {state_id: $from_id})"
            "-[r:NAVIGATES_TO {trigger_key: $trigger_key}]->"
            "(b:State {state_id: $to_id}) "
            "SET r.attempt_count = coalesce(r.attempt_count, 0) + 1, "
            "    r.locate_success_count = coalesce(r.locate_success_count, 0) + "
            "      CASE WHEN $located THEN 1 ELSE 0 END, "
            "    r.action_success_count = coalesce(r.action_success_count, 0) + "
            "      CASE WHEN $action_succeeded THEN 1 ELSE 0 END, "
            "    r.last_success_at = CASE WHEN $action_succeeded THEN datetime() "
            "      ELSE r.last_success_at END, "
            "    r.last_failure_at = CASE WHEN $action_succeeded THEN r.last_failure_at "
            "      ELSE datetime() END, "
            "    r.trigger_xpath = CASE WHEN $action_succeeded AND $xpath IS NOT NULL "
            "      THEN $xpath ELSE r.trigger_xpath END",
            from_id=from_state_id,
            to_id=to_state_id,
            trigger_key=trigger_key,
            located=located,
            action_succeeded=action_succeeded,
            xpath=xpath_fallback,
        )


async def heal_edge_trigger(
    from_state_id: str,
    to_state_id: str,
    trigger_key: str,
    *,
    new_xpath: str,
    new_text: str | None,
    new_locator: dict | None,
) -> None:
    """클라이언트가 보정 매칭한 edge trigger 의 descriptor 를 현재 DOM 값으로 교체.

    trigger_key 는 edge 의 identity 이므로 바꾸지 않는다 — locator/xpath/text 만 갱신해
    다음 실행에서 정확 매칭이 다시 성립하게 한다.
    """
    async with _drv().session() as session:
        await session.run(
            "MATCH (a:State {state_id: $from_id})"
            "-[r:NAVIGATES_TO {trigger_key: $trigger_key}]->"
            "(b:State {state_id: $to_id}) "
            "SET r.trigger_xpath = $xpath, "
            "    r.trigger_text = coalesce($text, r.trigger_text), "
            "    r.semantic_locator_json = coalesce($locator_json, r.semantic_locator_json), "
            "    r.last_healed_at = datetime()",
            from_id=from_state_id,
            to_id=to_state_id,
            trigger_key=trigger_key,
            xpath=new_xpath,
            text=new_text,
            locator_json=(
                json.dumps(new_locator, ensure_ascii=False) if new_locator else None
            ),
        )


# 가중 경로 비용. hop 기본 1.0 에:
#   - 실패율 페널티: (attempt - action_success)/(attempt+1) — +1 스무딩으로 표본
#     적을 때 과잉 페널티 방지, 성공이 쌓이면 자연 감쇠. 깨진 1-hop 보다 검증된
#     2-hop 이 선호되도록 계수 3.0 (1회 실패 시 +1.5 > hop 1개 추가 비용)
#   - locator 페널티: semantic locator 없는 엣지(xpath 단독)는 깨지기 쉬움
#   - 로그인 페널티: requires_auth 페이지 경유는 반 hop 추가 비용
_FAIL_PENALTY = 3.0
_NO_LOCATOR_PENALTY = 0.25
_AUTH_PENALTY = 0.5
_MAX_HOPS = 20


def _edge_cost(rel: dict, requires_auth: bool) -> float:
    attempt = rel.get("attempt_count") or 0
    success = rel.get("action_success_count") or 0
    fail = max(attempt - success, 0)
    cost = 1.0 + _FAIL_PENALTY * (fail / (attempt + 1))
    if not rel.get("semantic_locator_json"):
        cost += _NO_LOCATOR_PENALTY
    if requires_auth:
        cost += _AUTH_PENALTY
    return cost


async def shortest_path(from_state_id: str, to_state_id: str) -> list[dict]:
    """비용 최소 경로 (가중 Dijkstra). 실행 실패 이력·locator 품질·auth 를 비용에 반영.

    allShortestPaths 는 최단 hop 안에서만 품질을 비교해 "짧지만 깨진 경로" 를
    벗어날 수 없다 — 전역 비용 탐색은 검증된 우회로(한 hop 더)를 선택할 수 있다.
    엣지 전체를 읽어 파이썬에서 탐색 — 그래프가 크롤 단위(수백~수천 엣지)라 충분히
    빠름. 같은 (from,to) 의 다중 엣지(trigger_key)는 비용 최소인 것만 사용.
    """
    if from_state_id == to_state_id:
        return []
    async with _drv().session() as session:
        result = await session.run(
            "MATCH (a:State)-[r:NAVIGATES_TO]->(b:State) "
            "RETURN a.state_id AS from_id, a.url AS from_url, "
            "       b.state_id AS to_id, b.url AS to_url, "
            "       coalesce(b.requires_auth, false) AS requires_auth, "
            "       properties(r) AS rel"
        )
        adj: dict[str, dict[str, dict]] = {}
        async for rec in result:
            rel = dict(rec["rel"])
            cost = _edge_cost(rel, rec["requires_auth"])
            edge = {
                "from_id": rec["from_id"],
                "from_url": rec["from_url"],
                "to_id": rec["to_id"],
                "to_url": rec["to_url"],
                "rel": rel,
                "cost": cost,
            }
            bucket = adj.setdefault(rec["from_id"], {})
            prev = bucket.get(rec["to_id"])
            if prev is None or cost < prev["cost"]:
                bucket[rec["to_id"]] = edge

    # (cost, hops, node) — cost 동률이면 hop 수 적은 쪽
    dist: dict[str, tuple[float, int]] = {from_state_id: (0.0, 0)}
    prev_edge: dict[str, dict] = {}
    pq: list[tuple[float, int, str]] = [(0.0, 0, from_state_id)]
    while pq:
        cost, hops, node = heapq.heappop(pq)
        if (cost, hops) > dist.get(node, (float("inf"), 0)):
            continue
        if node == to_state_id:
            break
        if hops >= _MAX_HOPS:
            continue
        for edge in adj.get(node, {}).values():
            nxt = edge["to_id"]
            ncost = cost + edge["cost"]
            if (ncost, hops + 1) < dist.get(nxt, (float("inf"), 0)):
                dist[nxt] = (ncost, hops + 1)
                prev_edge[nxt] = edge
                heapq.heappush(pq, (ncost, hops + 1, nxt))

    if to_state_id not in prev_edge:
        return []
    edges: list[dict] = []
    node = to_state_id
    while node != from_state_id:
        edge = prev_edge[node]
        edges.append(edge)
        node = edge["from_id"]
    edges.reverse()

    steps = []
    for edge in edges:
        rel = edge["rel"]
        steps.append(
            {
                "trigger_xpath": rel.get("trigger_xpath"),
                "trigger_text": rel.get("trigger_text"),
                "trigger_key": rel.get("trigger_key"),
                "action_type": rel.get("action_type") or "click",
                "semantic_locator": (
                    json.loads(rel["semantic_locator_json"])
                    if rel.get("semantic_locator_json") else None
                ),
                "action_value": rel.get("action_value"),
                "action_success_count": rel.get("action_success_count") or 0,
                "attempt_count": rel.get("attempt_count") or 0,
                "from_url": edge["from_url"],
                "to_url": edge["to_url"],
                "from_state_id": edge["from_id"],
                "to_state_id": edge["to_id"],
            }
        )
    return steps
