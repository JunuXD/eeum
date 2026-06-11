import heapq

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


async def resolve_start(state_id: str, url: str | None) -> str | None:
    """길찾기 출발 노드 해석.

    1순위: state_id(url+dom_hash) 정확 일치 — 정적 페이지·SPA 상태 구분 유지.
    2순위: 같은 URL 의 노드 (나가는 엣지가 가장 많은 것) — 콘텐츠 허브(홈/뉴스 등)는
           dom_hash 가 매번 흔들려 1순위가 실패하므로 URL 로 폴백해 출발점을 잡는다.
    반환: 그래프에 실제 존재하는 state_id, 없으면 None.
    """
    if state_id and await state_exists(state_id):
        return state_id
    if not url:
        return None
    async with _drv().session() as session:
        result = await session.run(
            "MATCH (a:State {url: $url}) "
            "RETURN a.state_id AS sid, COUNT { (a)-[:NAVIGATES_TO]->() } AS out "
            "ORDER BY out DESC LIMIT 1",
            url=url,
        )
        rec = await result.single()
        return rec["sid"] if rec else None


async def upsert_state(
    state_id: str,
    url: str,
    dom_hash: str,
    is_login_page: bool = False,
    requires_auth: bool = False,
) -> None:
    async with _drv().session() as session:
        await session.run(
            "MERGE (s:State {state_id: $state_id}) "
            "SET s.url = $url, s.dom_hash = $dom_hash, "
            "    s.is_login_page = $is_login_page, "
            "    s.requires_auth = $requires_auth",
            state_id=state_id,
            url=url,
            dom_hash=dom_hash,
            is_login_page=is_login_page,
            requires_auth=requires_auth,
        )


async def add_edge(
    from_state_id: str,
    to_state_id: str,
    trigger_xpath: str | None,
    trigger_text: str | None,
) -> None:
    async with _drv().session() as session:
        await session.run(
            "MERGE (a:State {state_id: $from_id}) "
            "MERGE (b:State {state_id: $to_id}) "
            "MERGE (a)-[r:NAVIGATES_TO]->(b) "
            "ON CREATE SET r.success_count = 0, r.fail_count = 0 "
            "SET r.trigger_xpath = $xpath, r.trigger_text = $text",
            from_id=from_state_id,
            to_id=to_state_id,
            xpath=trigger_xpath,
            text=trigger_text,
        )


async def record_edge_result(
    from_state_id: str, to_state_id: str, success: bool
) -> bool:
    """클라이언트 실행 피드백으로 엣지 성공/실패 카운터 증가. 엣지 존재 여부 반환."""
    prop = "success_count" if success else "fail_count"
    async with _drv().session() as session:
        result = await session.run(
            "MATCH (a:State {state_id: $from_id})"
            "-[r:NAVIGATES_TO]->(b:State {state_id: $to_id}) "
            f"SET r.{prop} = coalesce(r.{prop}, 0) + 1 "
            "RETURN r",
            from_id=from_state_id,
            to_id=to_state_id,
        )
        return await result.single() is not None


# 가중 경로 비용. hop 기본 1.0 에:
#   - 실패율 페널티: 실패 1회(성공 0)면 +1.5 → 깨진 1-hop 보다 멀쩡한 2-hop 이 선호됨.
#     +1 스무딩으로 표본 적을 때 과잉 페널티 방지, 성공이 쌓이면 자연 감쇠 (신선도 회복).
#   - 로그인 페널티: requires_auth 페이지 경유는 반 hop 추가 비용.
_FAIL_PENALTY = 3.0
_AUTH_PENALTY = 0.5
_MAX_HOPS = 20


def _edge_cost(success: int, fail: int, requires_auth: bool) -> float:
    cost = 1.0 + _FAIL_PENALTY * (fail / (success + fail + 1))
    if requires_auth:
        cost += _AUTH_PENALTY
    return cost


async def shortest_path(from_state_id: str, to_state_id: str) -> list[dict]:
    """비용 최소 경로 (Dijkstra). 각 hop 에 from/to state_id 포함 — 피드백 엣지 매핑용.

    neo4j shortestPath 는 hop 수만 보므로, 성공률·auth 비용을 반영하려고 엣지 전체를
    읽어 파이썬에서 Dijkstra. 그래프가 크롤 단위(수백~수천 엣지)라 충분히 빠름.
    """
    if from_state_id == to_state_id:
        return []
    async with _drv().session() as session:
        result = await session.run(
            "MATCH (a:State)-[r:NAVIGATES_TO]->(b:State) "
            "RETURN a.state_id AS from_id, a.url AS from_url, "
            "       b.state_id AS to_id, b.url AS to_url, "
            "       coalesce(b.requires_auth, false) AS requires_auth, "
            "       r.trigger_xpath AS trigger_xpath, r.trigger_text AS trigger_text, "
            "       coalesce(r.success_count, 0) AS success_count, "
            "       coalesce(r.fail_count, 0) AS fail_count"
        )
        adj: dict[str, list[dict]] = {}
        async for rec in result:
            adj.setdefault(rec["from_id"], []).append(dict(rec))

    # (cost, hops, node) — cost 동률이면 hop 수 적은 쪽
    dist: dict[str, tuple[float, int]] = {from_state_id: (0.0, 0)}
    prev: dict[str, dict] = {}
    pq: list[tuple[float, int, str]] = [(0.0, 0, from_state_id)]
    while pq:
        cost, hops, node = heapq.heappop(pq)
        if (cost, hops) > dist.get(node, (float("inf"), 0)):
            continue
        if node == to_state_id:
            break
        if hops >= _MAX_HOPS:
            continue
        for edge in adj.get(node, []):
            nxt = edge["to_id"]
            ncost = cost + _edge_cost(
                edge["success_count"], edge["fail_count"], edge["requires_auth"]
            )
            if (ncost, hops + 1) < dist.get(nxt, (float("inf"), 0)):
                dist[nxt] = (ncost, hops + 1)
                prev[nxt] = edge
                heapq.heappush(pq, (ncost, hops + 1, nxt))

    if to_state_id not in prev:
        return []
    edges: list[dict] = []
    node = to_state_id
    while node != from_state_id:
        edge = prev[node]
        edges.append(edge)
        node = edge["from_id"]
    edges.reverse()
    return [
        {
            "trigger_xpath": e["trigger_xpath"],
            "trigger_text": e["trigger_text"],
            "from_url": e["from_url"],
            "to_url": e["to_url"],
            "from_state_id": e["from_id"],
            "to_state_id": e["to_id"],
        }
        for e in edges
    ]
