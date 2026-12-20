"""
Rate limiting configuration for Philixa API.
Uses SlowAPI (wrapper around the `limits` library) with Redis storage in production
and automatic in-memory fallback for tests/local environments.
Key func = client IP address via get_remote_address.
"""

import os

from slowapi import Limiter
from slowapi.util import get_remote_address

from app.core.config import get_settings

_settings = get_settings()
_use_redis = (
    _settings.app_env.lower() in ("production", "prod")
    or os.getenv("PHILIXA_RATE_LIMIT_USE_REDIS", "0") == "1"
)
_storage_uri = _settings.redis_url if _use_redis else "memory://"

# Global limiter instance - imported by main.py and individual route modules.
# Generous default (300/min) protects endpoints without throttling normal UI polling.
limiter = Limiter(
    key_func=get_remote_address,
    default_limits=["300/minute"],
    storage_uri=_storage_uri,
    in_memory_fallback=["300/minute"],
    in_memory_fallback_enabled=True,
)
