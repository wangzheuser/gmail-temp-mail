from __future__ import annotations

import os

os.environ.setdefault("DATABASE_PATH", ":memory:")

from app import asgi as asgi_module
from app import main as main_module


def test_asgi_entrypoint_reuses_main_app_instance():
    assert asgi_module.app is main_module.app
