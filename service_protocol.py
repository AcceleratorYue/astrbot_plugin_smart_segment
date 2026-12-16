"""SmartSegment 官方插件间服务协议（AstrBot 4.30.4+）。"""

from __future__ import annotations

from typing import Protocol

try:
    from .service_compat import service_contract
except ImportError:  # pragma: no cover
    from service_compat import service_contract  # type: ignore[no-redef]


@service_contract("smart-segment")
class SmartSegmentService(Protocol):
    """供其他插件按需使用拟人分段引擎切分文本。"""

    async def segment_text(self, text: str, *, use_jev: bool = False) -> list[str]:
        """按当前插件配置切分回复文本为气泡列表。"""
        ...
