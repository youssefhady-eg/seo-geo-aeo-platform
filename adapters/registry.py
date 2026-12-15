from typing import Any

from adapters.base import Adapter, NotSupported
from adapters.custom.adapter import CustomAdapter
from adapters.salla.adapter import SallaAdapter
from adapters.shopify.adapter import ShopifyAdapter
from adapters.vondera.adapter import VonderaAdapter
from adapters.wordpress.adapter import WordPressAdapter
from adapters.zid.adapter import ZidAdapter

ADAPTERS: dict[str, type[Adapter]] = {
    "wordpress": WordPressAdapter,
    "custom": CustomAdapter,
    "shopify": ShopifyAdapter,
    "vondera": VonderaAdapter,
    "salla": SallaAdapter,
    "zid": ZidAdapter,
}


def get_adapter(platform: str, domain: str, credentials: dict[str, Any]) -> Adapter:
    if platform not in ADAPTERS:
        raise NotSupported(f"No adapter for platform '{platform}' yet")
    return ADAPTERS[platform](domain, credentials)
