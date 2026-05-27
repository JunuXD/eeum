from openai import AsyncOpenAI

from core.config import settings
from services import metrics


_client: AsyncOpenAI | None = None


def _openai() -> AsyncOpenAI:
    global _client
    if _client is None:
        _client = AsyncOpenAI(api_key=settings.openai_api_key)
    return _client


async def embed(texts: list[str]) -> list[list[float]]:
    if not texts:
        return []
    response = await _openai().embeddings.create(
        model=settings.embedding_model,
        input=texts,
    )
    usage = getattr(response, "usage", None)
    if usage is not None:
        metrics.add_embedding(getattr(usage, "total_tokens", 0) or 0)
    return [item.embedding for item in response.data]


async def embed_one(text: str) -> list[float]:
    vectors = await embed([text])
    return vectors[0]
