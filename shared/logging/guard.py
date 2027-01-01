"""Bound repeated onboarding hints for ignored official QQ sessions."""

from collections import OrderedDict
from time import monotonic

_last_hint: OrderedDict[tuple[str, str], float] = OrderedDict()
_MAX_SESSIONS = 1024
_HINT_SECONDS = 600


def should_log_guard_hint(kind: str, session_id: str) -> bool:
    key = (kind, session_id)
    now = monotonic()
    last = _last_hint.get(key)
    if last is not None and now - last < _HINT_SECONDS:
        return False
    _last_hint[key] = now
    _last_hint.move_to_end(key)
    if len(_last_hint) > _MAX_SESSIONS:
        _last_hint.popitem(last=False)
    return True
