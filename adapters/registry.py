from typing import Any

from adapters.base import Adapter, NotSupported
from adapters.wordpress.adapter import WordPressAdapter

ADAPTERS: dict[str, type[Adapter]] = {"wordpress": WordPressAdapter}


def get_adapter(platform: str, domain: str, credentials: dict[str, Any]) -> Adapter:
    if platform not in ADAPTERS:
        raise NotSupported(f"No adapter for platform '{platform}' yet")
    return ADAPTERS[platform](domain, credentials)
