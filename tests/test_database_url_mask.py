"""Tests for shared.security.database_url."""

from shared.security.database_url import mask_database_url


def test_mask_database_url_hides_password() -> None:
    url = "postgresql+asyncpg://dbuser:secret-pass@db.example.com:5432/cyxcbot"
    assert mask_database_url(url) == (
        "postgresql+asyncpg://dbuser:***@db.example.com:5432/cyxcbot"
    )


def test_mask_database_url_sqlite_unchanged() -> None:
    url = "sqlite+aiosqlite:///data/cyxcbot.db"
    assert mask_database_url(url) == url


def test_mask_database_url_omits_query_and_fragment():
    assert (
        mask_database_url("postgresql://user@db/app?password=sample#fragment")
        == "postgresql://***@db/app"
    )
    assert (
        mask_database_url("sqlite+aiosqlite:///data/app.db?key=sample")
        == "sqlite+aiosqlite:///data/app.db"
    )
    assert mask_database_url("postgresql://db/app#fragment") == "postgresql://db/app"


def test_mask_database_url_does_not_echo_ambiguous_credentials():
    for url in (
        "postgresql://user:sample?abc@db/app",
        "postgresql://user:sample#abc@db/app",
        "postgresql://db/app?password=sample@sample",
    ):
        assert "sample" not in mask_database_url(url)
