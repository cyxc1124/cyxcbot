"""Check EXIF privacy through real image processing and the three output sinks."""

import logging
import runpy
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image

MARKER = "fixture-artist"
WARNING = "Pillow warning probe"


def test_exif_is_not_logged_even_at_debug(tmp_path):
    # Keep the process-wide logger setup and the file sink isolated from pytest.
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(Path(__file__).resolve())],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "SQLALCHEMY_DATABASE_URL": "sqlite+aiosqlite:///:memory:",
            "LOG_LEVEL": "DEBUG",
            "LOG_FILE_LEVEL": "DEBUG",
            "WEB_ADMIN_ENABLED": "true",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    disk = next(tmp_path.glob("data/logs/*.log")).read_text(encoding="utf-8")
    for output in (result.stdout, disk):
        assert MARKER not in output
        assert output.count(WARNING) == 1


if __name__ == "__main__":
    import nonebot
    from nonebot.log import logger

    # Generate the short EXIF value before collecting any DEBUG records.
    exif = Image.Exif()
    exif[315] = MARKER
    stream = BytesIO()
    Image.new("RGB", (8, 8)).save(stream, "JPEG", exif=exif)
    data = stream.getvalue()
    assert MARKER.encode() in data

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    with (
        patch("shared.db.alembic_repair.repair_alembic_version_if_needed"),
        patch.object(nonebot, "load_plugins"),
    ):
        runpy.run_path(str(root / "bot.py"))
    from plugins.ai_image_detector.image import image_media_type
    from shared.logging.broadcast import get_log_hub
    from utils.vision_api.image import prepare_vision_image, preview_jpeg

    assert image_media_type(data) == "image/jpeg"
    prepare_vision_image(data)
    assert preview_jpeg(data, 512, 80)
    logging.getLogger("PIL.TiffImagePlugin").warning(WARNING)
    logger.complete()
    web = [entry.message for entry in get_log_hub().recent(limit=0)]
    assert web.count(WARNING) == 1
    assert all(MARKER not in message for message in web)
