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


async def shortest_path(from_state_id: str, to_state_id: str) -> list[dict]:
    """Return the highest-quality path among all shortest paths."""
    if from_state_id == to_state_id:
        return []
    async with _drv().session() as session:
        result = await session.run(
            "MATCH p = allShortestPaths((a:State {state_id: $from_id})"
            "-[:NAVIGATES_TO*..20]->(b:State {state_id: $to_id})) "
            "WITH p LIMIT 50 "
            "WITH p, reduce(quality = 0.0, r IN relationships(p) | quality + "
            "  CASE WHEN r.semantic_locator_json IS NULL THEN 0.0 ELSE 1.0 END + "
            "  CASE WHEN coalesce(r.attempt_count, 0) = 0 THEN 0.0 "
            "       ELSE toFloat(coalesce(r.action_success_count, 0)) / r.attempt_count END"
            ") AS quality "
            "ORDER BY quality DESC LIMIT 1 "
            "RETURN [i IN range(0, size(relationships(p)) - 1) | {"
            "  rel: properties(relationships(p)[i]), "
            "  from_state_id: nodes(p)[i].state_id, to_state_id: nodes(p)[i + 1].state_id, "
            "  from_url: nodes(p)[i].url, to_url: nodes(p)[i + 1].url"
            "}] AS steps",
            from_id=from_state_id,
            to_id=to_state_id,
        )
        record = await result.single()
        if not record:
            return []
        steps = []
        for raw in record["steps"]:
            rel = dict(raw["rel"])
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
                    "from_url": raw["from_url"],
                    "to_url": raw["to_url"],
                    "from_state_id": raw["from_state_id"],
                    "to_state_id": raw["to_state_id"],
                }
            )
        return steps
