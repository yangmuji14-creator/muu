"""Backward-compatibility re-export shim for provider_models.

Canonical implementation now lives in ``core.llm.provider_models``.
"""

from core.llm.provider_models import (  # noqa: F401
    PROVIDER_APIS,
    ProviderApiDef,
    fetch_models,
    fetch_or_fallback,
    get_fallback_models,
    get_provider_config,
)

__all__ = [
    "PROVIDER_APIS",
    "ProviderApiDef",
    "fetch_models",
    "fetch_or_fallback",
    "get_fallback_models",
    "get_provider_config",
]
