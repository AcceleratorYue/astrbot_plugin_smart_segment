from typing import Protocol

class SmartSegmentService(Protocol):
    async def segment_text(self, text: str, *, use_jev: bool = False) -> list[str]: ...
