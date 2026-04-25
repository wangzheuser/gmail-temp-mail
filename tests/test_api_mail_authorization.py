from __future__ import annotations

from datetime import UTC, datetime, timedelta

import jwt
from fastapi.testclient import TestClient

from app.config import Settings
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


def test_mail_list_is_scoped_to_address_id_not_only_address(tmp_path):
    settings = Settings(
        service_api_key="service-key",
        jwt_secret="jwt-secret",
        database_path=str(tmp_path / "app.db"),
    )
    app = create_app(settings=settings)
    database = app.state.database
    now = datetime.now(UTC)

    old_alias = database.create_alias(
        address="old.alias+oldtag@gmail.com",
        account_address="base@gmail.com",
        created_at=now - timedelta(hours=2),
        expires_at=now - timedelta(hours=1),
        start_uid=1,
    )
    new_alias = database.create_alias(
        address="new.alias+newtag@gmail.com",
        account_address="base@gmail.com",
        created_at=now,
        expires_at=now + timedelta(hours=1),
        start_uid=10,
    )

    database.create_mail(
        alias_id=old_alias.id,
        address=new_alias.address,
        source="sender@example.com",
        message_id="<old@example.com>",
        raw="leaked raw",
        gmail_uid=2,
    )
    database.create_mail(
        alias_id=new_alias.id,
        address=new_alias.address,
        source="sender@example.com",
        message_id="<new@example.com>",
        raw="new raw",
        gmail_uid=11,
    )

    client = TestClient(app)
    token = _make_token(alias_id=new_alias.id, address=new_alias.address, secret="jwt-secret")

    response = client.get("/api/mails", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1
    assert [mail["raw"] for mail in body["results"]] == ["new raw"]
