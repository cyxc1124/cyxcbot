"""Initialize independent file databases for push test fixtures."""

from pathlib import Path

import pytest
from sqlalchemy import MetaData, Table
from sqlalchemy.ext.asyncio import AsyncEngine

_EMPTY_DATABASES = pytest.StashKey[dict[tuple[Table, ...], bytes]]()


async def initialize_push_database(
    engine: AsyncEngine, path: Path, metadata: MetaData, config: pytest.Config
) -> None:
    """Only reuse the empty schema. Connections, transactions and files stay local."""
    sqlite = engine.dialect.name == "sqlite"
    if sqlite:
        templates = config.stash.setdefault(_EMPTY_DATABASES, {})
        tables = tuple(metadata.tables.values())
        if tables in templates:
            path.write_bytes(templates[tables])
            return

    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)

    if sqlite:
        # Close the last connection before copying the committed, still empty file.
        await engine.dispose()
        templates[tables] = path.read_bytes()
