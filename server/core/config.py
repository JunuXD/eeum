from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    openai_api_key: str
    embedding_model: str = "text-embedding-3-small"
    embedding_dim: int = 1536
    chat_model: str = "gpt-4o-mini"
    # judge 는 chat 보다 약하고 저렴한 모델로 분리해서 토큰 비용을 줄임.
    # gpt-4.1-nano: non-reasoning + 가장 저렴. judge 단순 채점에 충분.
    # 필요 시 .env 에서 JUDGE_MODEL=... 로 override.
    judge_model: str = "gpt-4.1-nano"
    # /dom/upload + /navigate cold-start 시 페이지 요약 생성용. 저렴한 모델 권장.
    summary_model: str = "gpt-4.1-nano"

    qdrant_url: str = "http://qdrant:6333"
    qdrant_collection: str = "dom_elements"

    neo4j_uri: str = "bolt://neo4j:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: str = "password"

    postgres_dsn: str = "postgresql://eeum:eeum@postgres:5432/eeum"

    session_ttl_seconds: int = 60 * 60 * 24 * 7

    # /navigate 피드백 루프가 적재하는 성공 사례 코퍼스 경로.
    # 빈 값이면 services/ 옆 (컨테이너 내부 — rebuild 시 소실). 운영에선
    # NAVIGATE_FEW_SHOT_PATH 를 volume 경로로 줘서 영속화.
    navigate_few_shot_path: str = ""


settings = Settings()
