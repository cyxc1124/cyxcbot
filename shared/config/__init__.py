"""Configuration service."""


class InvalidStoredList(ValueError):
    """A partial or invalid snapshot must never replace its source list."""

    def __init__(self, label: str):
        super().__init__(
            f"{label}列表存在无效或重复记录，本次未写入。请先备份并修复原配置，再刷新后重试。"
        )
