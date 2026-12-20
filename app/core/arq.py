import json
from typing import Optional
import logging

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings
from app.core.config import get_settings

logger = logging.getLogger(__name__)

# Global ARQ Redis pool instance
arq_pool: Optional[ArqRedis] = None
JOB_OWNER_PREFIX = "philixa:job_owner:"


async def register_job_owner(
    pool: object,
    job_id: str | None,
    organization_id: str | None,
    user_id: str | None,
    ttl_seconds: int = 86400,
) -> None:
    """Record tenant/user ownership metadata for an ARQ job in Redis."""
    if not pool or not job_id or not organization_id or not hasattr(pool, "set"):
        return
    try:
        payload = json.dumps({"organization_id": organization_id, "user_id": user_id or ""})
        await pool.set(f"{JOB_OWNER_PREFIX}{job_id}", payload, ex=ttl_seconds)
    except Exception as exc:
        logger.warning("Failed to record job ownership for %s: %s", job_id, exc)

async def init_arq_pool() -> None:
    """Initialize the ARQ Redis connection pool for background jobs."""
    global arq_pool
    try:
        settings = get_settings()
        redis_settings = RedisSettings.from_dsn(settings.redis_url)
        arq_pool = await create_pool(redis_settings)
        logger.info("ARQ Redis pool initialized successfully.")
    except Exception as e:
        logger.error(f"Failed to initialize ARQ Redis pool: {e}")
        raise

async def close_arq_pool() -> None:
    """Close the ARQ Redis connection pool gracefully."""
    global arq_pool
    if arq_pool is not None:
        await arq_pool.close()
        arq_pool = None
        logger.info("ARQ Redis pool closed safely.")

def get_arq_pool() -> Optional[ArqRedis]:
    global arq_pool
    return arq_pool
 