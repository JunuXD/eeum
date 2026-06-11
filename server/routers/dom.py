from fastapi import APIRouter

from models.schemas import (
    DomElementHealRequest,
    DomStateRequest,
    DomStateResponse,
    DomTransitionRequest,
    DomTransitionResponse,
    DomTransitionResultRequest,
)
from services import auth, embedding, graph, page_summary, session, vector_store


router = APIRouter(prefix="/dom", tags=["dom"])


async def _state_vectors(
    url: str, summary: str, element_names: list[str], page_identity=None
) -> tuple[list[float], list[float] | None]:
    """요약 임베딩 + 재랭킹용 rerank_text 임베딩을 배치 1회로 계산."""
    if not element_names:
        return await embedding.embed_one(summary), None
    vectors = await embedding.embed(
        [summary, page_summary.rerank_text(url, element_names, page_identity)]
    )
    return vectors[0], vectors[1]


async def _store_state(req: DomStateRequest) -> bool:
    created = not await graph.state_exists(req.url)
    meta = auth.detect(req.url, req.elements)
    page_identity = getattr(req, "page_identity", None)
    identity_payload = (
        page_identity.model_dump()
        if hasattr(page_identity, "model_dump")
        else page_identity
    )
    summary = await page_summary.summarize(req.url, req.elements, page_identity)
    element_names = page_summary.element_names(req.elements)
    target_elements = page_summary.target_elements(req.elements)
    vector, rerank_vector = await _state_vectors(
        req.url, summary, element_names, page_identity
    )
    await vector_store.upsert_state(
        state_id=req.url,
        url=req.url,
        summary=summary,
        vector=vector,
        element_names=element_names,
        target_elements=target_elements,
        page_identity=identity_payload,
        is_login_page=meta["is_login_page"],
        requires_auth=meta["requires_auth"],
        rerank_vector=rerank_vector,
    )
    await graph.upsert_state(
        req.url,
        req.url,
        is_login_page=meta["is_login_page"],
        requires_auth=meta["requires_auth"],
    )
    return created


@router.post("/state", response_model=DomStateResponse)
async def state(req: DomStateRequest) -> DomStateResponse:
    session_id, expires_at = await session.touch_or_create(req.session_id)
    created = await _store_state(req)
    return DomStateResponse(
        session_id=session_id,
        expires_at=expires_at,
        created=created,
    )


@router.post("/transition", response_model=DomTransitionResponse)
async def transition(req: DomTransitionRequest) -> DomTransitionResponse:
    session_id, expires_at = await session.touch_or_create(req.session_id)
    if req.from_state_id == req.to_state_id:
        stored = False
    elif not await graph.state_exists(req.from_state_id):
        stored = False
    elif not await graph.state_exists(req.to_state_id):
        stored = False
    else:
        stored = await graph.add_transition(
            from_state_id=req.from_state_id,
            to_state_id=req.to_state_id,
            action_type=req.action_type,
            trigger_key=req.trigger_key,
            semantic_locator=req.semantic_locator,
            xpath_fallback=req.xpath_fallback,
            trigger_text=req.trigger_text,
            action_value=req.action_value,
        )
    return DomTransitionResponse(
        session_id=session_id,
        expires_at=expires_at,
        stored=stored,
    )


@router.post("/element/heal")
async def element_heal(req: DomElementHealRequest) -> dict:
    """클라이언트 resolver 의 보정 매칭(heal) 결과를 저장본에 반영.

    페이지가 바뀌어 낡아진 xpath/locator 를 실행 시점에 실제로 매칭된 요소의
    값으로 교체한다 — Qdrant target_elements 와 (graph hop 이었다면) Neo4j edge.
    """
    healed_vector = await vector_store.heal_target_element(
        req.state_id,
        old_xpath=req.old_xpath,
        new_xpath=req.xpath,
        new_text=req.text,
        new_locator=req.semantic_locator,
    )
    healed_edge = False
    if req.trigger_key and req.from_state_id and req.to_state_id:
        await graph.heal_edge_trigger(
            req.from_state_id,
            req.to_state_id,
            req.trigger_key,
            new_xpath=req.xpath,
            new_text=req.text,
            new_locator=req.semantic_locator,
        )
        healed_edge = True
    return {"status": "ok", "healed_vector": healed_vector, "healed_edge": healed_edge}


@router.post("/transition/result")
async def transition_result(req: DomTransitionResultRequest) -> dict:
    await graph.record_transition_result(
        from_state_id=req.from_state_id,
        to_state_id=req.to_state_id,
        trigger_key=req.trigger_key,
        located=req.located,
        action_succeeded=req.action_succeeded,
        xpath_fallback=req.xpath_fallback,
    )
    return {"status": "ok"}
