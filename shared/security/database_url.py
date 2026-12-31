"""Sanitize database URLs for logs."""


def mask_database_url(url: str) -> str:
    """Hide credentials while keeping driver/host/db name visible."""
    base = url.partition("?")[0].partition("#")[0]
    # An @ after a delimiter could belong to the query or to an unescaped password.
    if "@" in url[len(base) :] or "://" not in base:
        return "(已设置)"
    url = base
    if "@" in url:
        scheme, rest = url.split("://", 1)
        if "@" in rest:
            creds, host_part = rest.rsplit("@", 1)
            if ":" in creds:
                user = creds.split(":", 1)[0]
                return f"{scheme}://{user}:***@{host_part}"
            return f"{scheme}://***@{host_part}"
    return url
