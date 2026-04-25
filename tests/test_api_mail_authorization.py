from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from fastapi.testclient import TestClient

from app.config import Settings

os.environ.setdefault("DATABASE_PATH", ":memory:")

from app.main import create_app


def _make_token(*, alias_id: int, address: str, secret: str) -> str:
    return jwt.encode(
        {
            "address_id": alias_id,
            "address": address,
            "exp": int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()),
        },
        secret,
        algorithm="HS256",
    )


def _create_test_app(tmp_path):
    settings = Settings(
        service_api_key="service-key",
        jwt_secret="jwt-secret",
        database_path=str(tmp_path / "app.db"),
    )
    app = create_app(settings=settings)
    return app, app.state.database


def _create_reused_address_scenario(database) -> tuple[Any, Any, dict[str, Any]]:
    now = datetime.now(UTC)
    address = "reuse.alias+sharedtag@gmail.com"

    old_alias = database.create_alias(
        address=address,
        account_address="base@gmail.com",
        created_at=now - timedelta(hours=2),
        expires_at=now - timedelta(hours=1),
        start_uid=1,
    )
    old_mail = database.create_mail(
        alias_id=old_alias.id,
        address=old_alias.address,
        source="sender@example.com",
        message_id="<old@example.com>",
        raw="leaked raw",
        gmail_uid=2,
    )

    assert database.delete_expired_aliases(now) == 1

    new_alias = database.create_alias(
        address=address,
        account_address="base@gmail.com",
        created_at=now,
        expires_at=now + timedelta(hours=1),
        start_uid=10,
    )

    return old_alias, new_alias, old_mail


def test_mail_list_is_scoped_to_address_id_not_only_address(tmp_path):
    app, database = _create_test_app(tmp_path)
    _, new_alias, _ = _create_reused_address_scenario(database)
    client = TestClient(app)
    token = _make_token(alias_id=new_alias.id, address=new_alias.address, secret="jwt-secret")

    response = client.get("/api/mails", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 0
    assert body["results"] == []


def test_single_mail_read_is_scoped_to_address_id_not_only_address(tmp_path):
    app, database = _create_test_app(tmp_path)
    _, new_alias, old_mail = _create_reused_address_scenario(database)
    client = TestClient(app)
    token = _make_token(alias_id=new_alias.id, address=new_alias.address, secret="jwt-secret")

    response = client.get(
        f"/api/mail/{old_mail['id']}",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200
    assert response.json() is None


def test_mail_delete_is_scoped_to_address_id_not_only_address(tmp_path):
    app, database = _create_test_app(tmp_path)
    old_alias, new_alias, old_mail = _create_reused_address_scenario(database)
    client = TestClient(app)
    token = _make_token(alias_id=new_alias.id, address=new_alias.address, secret="jwt-secret")

    response = client.delete(
        f"/api/mails/{old_mail['id']}",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200
    assert response.json() == {"success": False}
    assert database.get_mail(old_mail["id"], old_alias.id, old_alias.address) is not None
