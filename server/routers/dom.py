from fastapi import APIRouter

from models.schemas import (
    DomCheckRequest,
    DomCheckResponse,
    DomUploadRequest,
    DomUploadResponse,
)
from services import (
    auth,
    element_ranker,
    embedding,
    graph,
    page_summary,
    session,
    vector_store,
)


router = APIRouter(prefix="/dom", tags=["dom"])


@router.post("/check", response_model=DomCheckResponse)
async def check(req: DomCheckRequest) -> DomCheckResponse:
    session_id, expires_at = await session.touch_or_create(req.session_id)
    hit = await graph.state_exists(req.state_id)
    return DomCheckResponse(
        session_id=session_id,
        expires_at=expires_at,
        cache_miss=not hit,
    )


@router.post("/upload", response_model=DomUploadResponse)
async def upload(req: DomUploadRequest) -> DomUploadResponse:
    session_id, expires_at = await session.touch_or_create(req.session_id)

    meta = auth.detect(req.url, req.elements)

    # 페이지 단위 요약 → 1 vector → state-level upsert
    summary = await page_summary.summarize(req.url, req.elements, req.page_text)
    vector = await embedding.embed_one(summary)
    stored = await vector_store.upsert_state(
        state_id=req.state_id,
        url=req.url,
        dom_hash=req.dom_hash,
        summary=summary,
        vector=vector,
        is_login_page=meta["is_login_page"],
        requires_auth=meta["requires_auth"],
        elements=element_ranker.select_actionable(req.elements),
    )

    await graph.upsert_state(
        req.state_id,
        req.url,
        req.dom_hash,
        is_login_page=meta["is_login_page"],
        requires_auth=meta["requires_auth"],
    )
    if req.referrer_state_id:
        trigger_text = None
        if req.trigger_xpath:
            for e in req.elements:
                if e.xpath == req.trigger_xpath:
                    trigger_text = e.text
                    break
        await graph.add_edge(
            from_state_id=req.referrer_state_id,
            to_state_id=req.state_id,
            trigger_xpath=req.trigger_xpath,
            trigger_text=trigger_text,
        )

    return DomUploadResponse(
        session_id=session_id,
        expires_at=expires_at,
        stored=stored,
    )
