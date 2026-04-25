# Minimal Project Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix the highest-impact correctness and operability issues with the smallest reversible code changes.

**Architecture:** Keep the current FastAPI + SQLite + background IMAP design. Tighten the existing authorization boundary from email address string to `alias_id`, add a small regression test suite around the risky behavior, add minimal SQLite lock tolerance, and make CI run tests before publishing the Docker image.

**Tech Stack:** Python 3.12, FastAPI, SQLite, PyJWT, pytest, httpx/TestClient, GitHub Actions.

---

## Scope

Included minimal fixes:

1. Track `tests/` in git and add focused regression tests.
2. Prevent address-only data bleed by filtering mail access by both `alias_id` and `address`.
3. Reduce SQLite write/read lock flakiness with connection timeout and `busy_timeout`.
4. Make `uvicorn app.main:app` behave like the documented production ASGI entrypoint.
5. Add a CI test gate before Docker publish.

Deferred follow-up because it is not a minimal patch:

- IMAP cursor optimization for avoiding repeated fetches from the oldest active alias start UID. That needs a separate design for per-alias scan state or sync windows.

## File Structure

- Modify `.gitignore` — stop ignoring `tests/` so regression tests can be committed.
- Create `tests/test_api_mail_authorization.py` — proves JWT access is isolated by `address_id`.
- Create `tests/test_db_connection.py` — proves SQLite connections get a busy timeout.
- Modify `app/db.py` — add SQLite timeout/pragma and include `alias_id` in mail queries.
- Modify `app/main.py` — pass `address_id` through mail query/delete calls; make module-level `app` start background sync.
- Modify `.github/workflows/docker-publish.yml` — run pytest before image build/push.

---

### Task 1: Make tests trackable and add failing authorization regression

**Files:**
- Modify: `.gitignore`
- Create: `tests/test_api_mail_authorization.py`

- [ ] **Step 1: Stop ignoring committed test files**

Edit `.gitignore` and remove only this line:

```gitignore
tests/
```

Keep `.dockerignore` unchanged so tests are still excluded from the runtime image.

- [ ] **Step 2: Add the failing API authorization test**

Create `tests/test_api_mail_authorization.py`:

```python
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
```

- [ ] **Step 3: Run test and verify it fails before implementation**

Run:

```bash
pytest tests/test_api_mail_authorization.py::test_mail_list_is_scoped_to_address_id_not_only_address -q
```

Expected before Task 2:

```text
FAILED ... assert body["count"] == 1
```

The current code filters by `address` only, so any inconsistent or future-migrated row with the same address but a different `alias_id` can be returned to the wrong token.

- [ ] **Step 4: Commit test-only regression**

Use the Lore protocol:

```bash
git add .gitignore tests/test_api_mail_authorization.py
git commit -m "Expose alias-id mail isolation regression

The mail API currently authorizes by address string instead of the stable alias id embedded in the JWT, so this test captures the intended isolation boundary before changing production code.

Confidence: high
Scope-risk: narrow
Tested: pytest tests/test_api_mail_authorization.py::test_mail_list_is_scoped_to_address_id_not_only_address -q fails as expected
Not-tested: full suite before implementation"
```

---

### Task 2: Enforce `alias_id` in mail reads and deletes

**Files:**
- Modify: `app/db.py`
- Modify: `app/main.py`
- Test: `tests/test_api_mail_authorization.py`

- [ ] **Step 1: Change database mail query signatures**

In `app/db.py`, replace the four mail access methods with versions that require both `alias_id` and `address`:

```python
    def list_mails(self, alias_id: int, address: str, limit: int, offset: int) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                '''
                SELECT id, address, source, message_id, raw, received_at, created_at
                FROM mails
                WHERE alias_id = ? AND address = ?
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                ''',
                (alias_id, address, limit, offset),
            ).fetchall()
        return [dict(row) for row in rows]

    def count_mails(self, alias_id: int, address: str) -> int:
        with self.connect() as connection:
            row = connection.execute(
                'SELECT count(*) AS count FROM mails WHERE alias_id = ? AND address = ?',
                (alias_id, address),
            ).fetchone()
        return int(row['count']) if row else 0

    def get_mail(self, mail_id: int, alias_id: int, address: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                '''
                SELECT id, address, source, message_id, raw, received_at, created_at
                FROM mails
                WHERE id = ? AND alias_id = ? AND address = ?
                ''',
                (mail_id, alias_id, address),
            ).fetchone()
        return dict(row) if row else None

    def delete_mail(self, mail_id: int, alias_id: int, address: str) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                'DELETE FROM mails WHERE id = ? AND alias_id = ? AND address = ?',
                (mail_id, alias_id, address),
            )
            connection.commit()
        return cursor.rowcount > 0
```

- [ ] **Step 2: Update `create_mail` to call the new `get_mail` signature**

In `app/db.py`, update the end of `create_mail`:

```python
        return self.get_mail(mail_id, alias_id, address)
```

- [ ] **Step 3: Update FastAPI route calls**

In `app/main.py`, update the mail routes:

```python
        results = current_database.list_mails(
            token_payload.address_id,
            token_payload.address,
            limit,
            offset,
        )
        count = (
            current_database.count_mails(token_payload.address_id, token_payload.address)
            if offset == 0
            else 0
        )
        return {'results': results, 'count': count}
```

```python
        return current_database.get_mail(
            mail_id,
            token_payload.address_id,
            token_payload.address,
        )
```

```python
        return {
            'success': current_database.delete_mail(
                mail_id,
                token_payload.address_id,
                token_payload.address,
            )
        }
```

- [ ] **Step 4: Run focused regression**

Run:

```bash
pytest tests/test_api_mail_authorization.py -q
```

Expected:

```text
1 passed
```

- [ ] **Step 5: Commit authorization fix**

```bash
git add app/db.py app/main.py tests/test_api_mail_authorization.py
git commit -m "Constrain mail access to JWT alias identity

Mail rows are now filtered by the alias id carried in the Bearer token in addition to the address string, preventing a future reused address from seeing or deleting rows owned by an older alias record.

Rejected: Match only on address | address strings are not a stable authorization boundary
Confidence: high
Scope-risk: narrow
Tested: pytest tests/test_api_mail_authorization.py -q
Not-tested: live Gmail IMAP sync"
```

---

### Task 3: Add minimal SQLite lock tolerance

**Files:**
- Modify: `app/db.py`
- Create: `tests/test_db_connection.py`

- [ ] **Step 1: Add failing busy-timeout test**

Create `tests/test_db_connection.py`:

```python
from __future__ import annotations

from app.db import Database


def test_sqlite_connections_configure_busy_timeout(tmp_path):
    database = Database(str(tmp_path / "app.db"))

    with database.connect() as connection:
        row = connection.execute("PRAGMA busy_timeout").fetchone()

    assert int(row[0]) >= 30000
```

- [ ] **Step 2: Run test and verify it fails before implementation**

Run:

```bash
pytest tests/test_db_connection.py::test_sqlite_connections_configure_busy_timeout -q
```

Expected before implementation:

```text
FAILED ... assert 5000 >= 30000
```

The Python sqlite3 default timeout is commonly 5000 ms, which is lower than the explicit project setting.

- [ ] **Step 3: Configure connection timeout and pragma**

In `app/db.py`, update `connect`:

```python
    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA busy_timeout = 30000')
        return connection
```

Keep WAL out of this minimal patch unless lock errors persist in production; WAL changes file-level behavior and deserve separate verification.

- [ ] **Step 4: Run database test**

Run:

```bash
pytest tests/test_db_connection.py -q
```

Expected:

```text
1 passed
```

- [ ] **Step 5: Commit SQLite tolerance fix**

```bash
git add app/db.py tests/test_db_connection.py
git commit -m "Add SQLite busy timeout for concurrent service access

The API and background sync thread can touch SQLite at the same time, so each connection now waits briefly for locks instead of failing immediately under normal light contention.

Rejected: Enable WAL in the same patch | broader persistence behavior change
Confidence: medium
Scope-risk: narrow
Tested: pytest tests/test_db_connection.py -q
Not-tested: sustained concurrent live IMAP sync"
```

---

### Task 4: Align module-level ASGI app with production behavior

**Files:**
- Modify: `app/main.py`

- [ ] **Step 1: Update module-level app construction**

At the end of `app/main.py`, replace:

```python
app = create_app()
```

with:

```python
app = create_app(start_background_sync=True)
```

This makes both commands start the same kind of app:

```bash
uvicorn app.asgi:app --host 0.0.0.0 --port 8080
uvicorn app.main:app --host 0.0.0.0 --port 8080
```

- [ ] **Step 2: Run import smoke with in-memory DB**

Run:

```bash
DATABASE_PATH=:memory: python - <<'PY'
from app.main import app
print(app.title)
print(type(app.state.mail_sync).__name__)
PY
```

Expected:

```text
gmail-temp-mail
MailSyncService
```

- [ ] **Step 3: Run existing tests**

Run:

```bash
pytest tests/test_api_mail_authorization.py tests/test_db_connection.py -q
```

Expected:

```text
2 passed
```

- [ ] **Step 4: Commit ASGI alignment**

```bash
git add app/main.py
git commit -m "Align direct ASGI app with production sync behavior

Running uvicorn app.main:app should not silently disable the background Gmail sync while app.asgi:app enables it, so the module-level app now uses the production sync setting.

Confidence: medium
Scope-risk: narrow
Tested: DATABASE_PATH=:memory: python import smoke; pytest tests/test_api_mail_authorization.py tests/test_db_connection.py -q
Not-tested: live Gmail IMAP login"
```

---

### Task 5: Run tests in CI before Docker publish

**Files:**
- Modify: `.github/workflows/docker-publish.yml`

- [ ] **Step 1: Add a test job**

In `.github/workflows/docker-publish.yml`, add this job before `publish`:

```yaml
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: '3.12'
          cache: 'pip'

      - name: Install dependencies
        run: python -m pip install --upgrade pip && python -m pip install -r requirements.txt

      - name: Run tests
        run: pytest -q
```

- [ ] **Step 2: Make publish depend on tests**

Change:

```yaml
  publish:
    runs-on: ubuntu-latest
```

to:

```yaml
  publish:
    needs: test
    runs-on: ubuntu-latest
```

- [ ] **Step 3: Run full local verification**

Run:

```bash
pytest -q
python -m compileall app
```

Expected:

```text
2 passed
```

and compileall exits with status `0`.

- [ ] **Step 4: Commit CI gate**

```bash
git add .github/workflows/docker-publish.yml
git commit -m "Gate Docker publishing on Python tests

The release workflow now validates the focused regression suite before building and pushing the GHCR image, keeping the published container aligned with tested behavior.

Confidence: high
Scope-risk: narrow
Tested: pytest -q; python -m compileall app
Not-tested: GitHub-hosted runner execution"
```

---

## Final Verification

- [ ] Install dependencies if the local environment is missing them:

```bash
python -m pip install -r requirements.txt
```

- [ ] Run the complete test suite:

```bash
pytest -q
```

Expected:

```text
2 passed
```

- [ ] Run syntax compilation:

```bash
python -m compileall app tests
```

Expected: command exits `0`.

- [ ] Inspect git status:

```bash
git status --short --branch
```

Expected: on `dev`, clean after commits.

## Self-Review

- Spec coverage: covers the analyzed minimal high-impact fixes except IMAP cursor optimization, which is explicitly deferred because it needs a larger state design.
- Placeholder scan: no `TBD`, no unbounded "add tests" instruction, and each code-changing task includes exact snippets and commands.
- Type consistency: `AddressTokenPayload.address_id` is already an `int`; new database signatures consistently accept `alias_id: int, address: str`.
