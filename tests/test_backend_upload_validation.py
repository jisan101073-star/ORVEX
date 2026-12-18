import io
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.main import validate_zip  # noqa: E402


def make_zip(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries:
            archive.writestr(name, content)
    return buffer.getvalue()


def test_valid_root_entrypoint_archive_passes_backend_validation():
    payload = make_zip([
        ("main.py", "print('hello from ORVEX')\n"),
        ("requirements.txt", "httpx>=0.27,<1.0\n"),
    ])
    validate_zip(payload)


def test_backend_rejects_parent_path():
    payload = make_zip([("main.py", "print('ok')"), ("../escape.py", "bad = 1")])
    with pytest.raises(HTTPException) as error:
        validate_zip(payload)
    assert error.value.status_code == 400


def test_backend_rejects_env_file():
    payload = make_zip([("main.py", "print('ok')"), (".env", "BOT_TOKEN=x")])
    with pytest.raises(HTTPException) as error:
        validate_zip(payload)
    assert error.value.status_code == 400
