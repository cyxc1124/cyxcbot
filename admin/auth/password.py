"""Password hashing with bcrypt."""

from collections import OrderedDict
from threading import Lock
from time import monotonic

import bcrypt
from nonebot.log import logger

# bcrypt only uses the first 72 bytes; 4.x truncated silently, 5.x raises ValueError.
BCRYPT_MAX_PASSWORD_BYTES = 72
_INVALID_HASH_INTERVAL = 60
_last_invalid_hash: OrderedDict[int, float] = OrderedDict()
_invalid_hash_lock = Lock()


def ensure_password_byte_length(password: str) -> str:
    if len(password.encode("utf-8")) > BCRYPT_MAX_PASSWORD_BYTES:
        raise ValueError("密码过长")
    return password


def _legacy_password_bytes(password: str) -> bytes:
    """Truncate to 72 bytes for verifying hashes created before byte-length validation."""
    return password.encode("utf-8")[:BCRYPT_MAX_PASSWORD_BYTES]


def hash_password(password: str) -> str:
    ensure_password_byte_length(password)
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def _report_invalid_hash(user_id: int) -> None:
    # Login and password changes run in worker threads and share this limit.
    with _invalid_hash_lock:
        now = monotonic()
        previous = _last_invalid_hash.get(user_id)
        if previous is not None and now - previous < _INVALID_HASH_INTERVAL:
            return
        _last_invalid_hash[user_id] = now
        _last_invalid_hash.move_to_end(user_id)
        if len(_last_invalid_hash) > 1024:
            _last_invalid_hash.popitem(last=False)
    logger.error("Web Admin 已保存的密码校验数据格式异常，用户 ID {}", user_id)


def stored_password_hash_bytes(
    password_hash: object, *, user_id: int | None
) -> bytes | None:
    # SQLite can return a BLOB for a text column. Never accept it as a credential.
    if isinstance(password_hash, str):
        try:
            return password_hash.encode("utf-8")
        except UnicodeEncodeError:
            pass
    if user_id is not None:
        _report_invalid_hash(user_id)
    return None


def verify_password(
    password: str, password_hash: object, *, user_id: int | None = None
) -> bool:
    try:
        candidate = _legacy_password_bytes(password)
    except UnicodeEncodeError:
        return False
    stored = stored_password_hash_bytes(password_hash, user_id=user_id)
    if stored is None:
        return False
    try:
        return bcrypt.checkpw(candidate, stored)
    except ValueError:
        if user_id is not None:
            _report_invalid_hash(user_id)
        return False
