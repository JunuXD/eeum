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
            "SET r.trigger_xpath = $xpath, r.trigger_text = $text",
            from_id=from_state_id,
            to_id=to_state_id,
            xpath=trigger_xpath,
            text=trigger_text,
        )


async def shortest_path(from_state_id: str, to_state_id: str) -> list[dict]:
    """Return ordered list of edge properties along the shortest path."""
    if from_state_id == to_state_id:
        return []
    async with _drv().session() as session:
        result = await session.run(
            "MATCH p = shortestPath((a:State {state_id: $from_id})"
            "-[:NAVIGATES_TO*..20]->(b:State {state_id: $to_id})) "
            "RETURN [rel IN relationships(p) | "
            "  {trigger_xpath: rel.trigger_xpath, trigger_text: rel.trigger_text}] AS hops, "
            "[node IN nodes(p) | {state_id: node.state_id, url: node.url}] AS states",
            from_id=from_state_id,
            to_id=to_state_id,
        )
        record = await result.single()
        if not record:
            return []
        hops = record["hops"]
        states = record["states"]
        steps = []
        for i, hop in enumerate(hops):
            steps.append(
                {
                    "trigger_xpath": hop["trigger_xpath"],
                    "trigger_text": hop["trigger_text"],
                    "from_url": states[i]["url"],
                    "to_url": states[i + 1]["url"],
                }
            )
        return steps
