"""Pass a safe failure reason to the caller that knows the media identity."""

from dataclasses import dataclass
from typing import Literal


@dataclass
class DownloadFailure:
    """Keep the boolean download API while deferring logs until retries finish."""

    reason: str = "无可用文件"

    def record(self, reason: str) -> Literal[False]:
        self.reason = reason
        return False
