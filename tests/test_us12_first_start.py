from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, current_thread

import pytest
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.exc import SQLAlchemyError

import app as flask_module
from app import AuditLog, StaffUser, SupportRequest, app, db


UTC_START = datetime(2025, 7, 1, 12, 15, tzinfo=timezone.utc)
REQUEST_DATA = {"description": "Test request", "area": "Bolton", "category": "cooling"}
INCLUDE_START = "?include=first_started_at"


def test_records_first_transition_in_utc_and_preserves_it(client, staff_headers, monkeypatch):
    class Clock(datetime):
        now_utc = UTC_START

        @classmethod
        def now(cls, tz):
            return cls.now_utc.astimezone(tz)

    monkeypatch.setattr(flask_module, "datetime", Clock)
    response = client.post(f"/api/requests{INCLUDE_START}", json=REQUEST_DATA)
    assert response.json["first_started_at"] is None
    url = f"/api/requests/{response.json['id']}{INCLUDE_START}"

    def patch(**changes):
        result = client.patch(url, json=changes, headers=staff_headers)
        assert result.status_code == 200
        return result.json["first_started_at"]

    assert patch(description="Edited") is None
    Clock.now_utc += timedelta(minutes=15)
    first_started = patch(status="in progress")
    assert datetime.fromisoformat(first_started) == Clock.now_utc
    assert datetime.fromisoformat(first_started).tzinfo == timezone.utc
    record = db.session.get(SupportRequest, response.json["id"])
    assert record.first_started_at == Clock.now_utc
    assert record.first_started_at.tzinfo == timezone.utc

    for changes in [
        {"status": "in progress"}, {"priority": "high"}, {"status": "completed"},
        {"status": "new"}, {"status": "in progress"},
    ]:
        Clock.now_utc += timedelta(minutes=5)
        assert patch(**changes) == first_started


@pytest.mark.parametrize("initial_status, next_status", [
    ("new", "completed"), ("in progress", "in progress"), ("completed", "in progress"),
])
def test_other_status_changes_do_not_infer_a_start(client, staff_headers, initial_status, next_status):
    from app import SupportRequest, db

    created = client.post(f"/api/requests{INCLUDE_START}", json=REQUEST_DATA)
    assert created.status_code == 201
    assert created.json["first_started_at"] is None
    request_id = created.json["id"]
    if initial_status != "new":
        # Seed a non-new status without the first-start transition stamp.
        row = db.session.get(SupportRequest, request_id)
        row.status = initial_status
        db.session.commit()
    response = client.patch(
        f"/api/requests/{request_id}{INCLUDE_START}",
        json={"status": next_status},
        headers=staff_headers,
    )
    assert response.status_code == 200
    assert response.json["first_started_at"] is None


def test_clients_cannot_supply_first_started_at(client, staff_headers):
    field = {"first_started_at": UTC_START.isoformat()}
    assert client.post("/api/requests", json={**REQUEST_DATA, **field}).status_code == 400
    created = client.post("/api/requests", json=REQUEST_DATA)
    assert "first_started_at" not in created.json
    url = f"/api/requests/{created.json['id']}{INCLUDE_START}"

    assert client.patch(url, json={"status": "in progress"}).status_code == 401
    assert client.patch(url, json={"status": "in progress", **field}, headers=staff_headers).status_code == 400
    saved = client.get(url, headers=staff_headers).json
    assert saved["status"] == "new"
    assert saved["first_started_at"] is None
    assert "first_started_at" not in client.get("/api/requests", headers=staff_headers).json[0]


def test_first_start_rolls_back_when_audit_insert_fails(client, staff_headers, monkeypatch):
    created = client.post("/api/requests", json=REQUEST_DATA)
    url = f"/api/requests/{created.json['id']}{INCLUDE_START}"
    monkeypatch.setitem(app.config, "PROPAGATE_EXCEPTIONS", False)

    def reject_audit(mapper, connection, target):
        if target.action == "update":
            raise SQLAlchemyError("Test audit failure")

    event.listen(AuditLog, "before_insert", reject_audit)
    try:
        assert client.patch(url, json={"status": "in progress"}, headers=staff_headers).status_code == 500
    finally:
        event.remove(AuditLog, "before_insert", reject_audit)

    saved = client.get(url, headers=staff_headers).json
    assert saved["status"] == "new"
    assert saved["first_started_at"] is None
    assert saved["updated_at"] == created.json["updated_at"]
    assert db.session.query(AuditLog).filter_by(action="update", resource_id=saved["id"]).count() == 0
    retried = client.patch(url, json={"status": "in progress"}, headers=staff_headers)
    assert retried.status_code == 200
    assert retried.json["first_started_at"] is not None


@pytest.fixture
def isolated_sqlite(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'requests.db').as_posix()}")
    monkeypatch.setitem(app.config, "TESTING", True)
    with app.app_context():
        monkeypatch.setitem(db.engines, None, engine)
        try:
            yield engine
        finally:
            db.session.remove()
            engine.dispose()


@pytest.fixture
def legacy_requests_db(isolated_sqlite):
    with isolated_sqlite.begin() as connection:
        connection.exec_driver_sql("""
            CREATE TABLE support_request (
                id INTEGER PRIMARY KEY, description VARCHAR(500) NOT NULL,
                category VARCHAR(50) NOT NULL, area VARCHAR(80) NOT NULL,
                priority VARCHAR(20) NOT NULL, status VARCHAR(20) NOT NULL,
                created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL,
                seeded BOOLEAN DEFAULT 0
            )
        """)
        connection.exec_driver_sql("""
            INSERT INTO support_request VALUES
              (7, 'Legacy request', 'cooling', 'Bolton', 'medium', 'in progress',
               '2025-07-01 10:00:00', '2025-07-01 11:00:00', 1)
        """)
    return isolated_sqlite


def test_legacy_migration_is_repeatable_and_preserves_requests(legacy_requests_db):
    for _ in range(2):
        result = app.test_cli_runner().invoke(args=["init-db"])
        assert result.exit_code == 0, result.exception

    columns = {column["name"]: column for column in inspect(legacy_requests_db).get_columns("support_request")}
    assert columns["first_started_at"]["nullable"]
    assert "seeded" in columns

    from hashlib import sha256

    token = "legacy-read-token"
    with app.app_context():
        db.session.add(StaffUser(
            username="legacy_reader",
            role="staff",
            is_active=True,
            token_hash=sha256(token.encode()).hexdigest(),
        ))
        db.session.commit()

    response = app.test_client().get(
        f"/api/requests/7{INCLUDE_START}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200
    assert response.json["description"] == "Legacy request"
    assert response.json["status"] == "in progress"
    assert response.json["created_at"] == "2025-07-01 10:00:00"
    assert response.json["updated_at"] == "2025-07-01 11:00:00"
    assert response.json["first_started_at"] is None


def test_start_sh_stops_when_schema_or_django_migrations_fail():
    """start.sh must run init-db before serving and must not swallow upgrade failures."""
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "start.sh"
    text = script.read_text(encoding="utf-8")
    assert "Upgrading Flask SQLite schema (init-db)" in text
    assert text.index("init-db") < text.index("python app.py")
    assert "python -m flask --app app init-db" in text
    assert "if ! PORT=" in text and "init-db" in text
    assert "if ! DJANGO_FLASK_API_URL=" in text and "migrate --noinput" in text
    # Migration failures must exit; incidental `|| true` on kill/wait is fine.
    assert "init-db" in text and "|| true" not in "\n".join(
        line for line in text.splitlines() if "init-db" in line or "migrate" in line
    )
    assert "Django migrations failed" in text
    assert "Flask schema upgrade failed" in text


def test_app_py_uses_init_db_and_exits_on_schema_failure():
    """python app.py must call init_db (not bare create_all) and abort on failure."""
    from pathlib import Path

    entry = Path(__file__).resolve().parents[1] / "app.py"
    text = entry.read_text(encoding="utf-8")
    assert "init_db()" in text
    assert "db.create_all()" not in text
    assert "Flask schema upgrade failed" in text


def test_failed_schema_upgrade_rolls_back_and_can_be_retried(legacy_requests_db):
    def fail_after_alter(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("ALTER TABLE support_request"):
            raise SQLAlchemyError("Injected schema upgrade failure")

    event.listen(legacy_requests_db, "after_cursor_execute", fail_after_alter)
    try:
        with pytest.raises(SQLAlchemyError, match="Injected schema upgrade failure"):
            flask_module.init_db()
    finally:
        event.remove(legacy_requests_db, "after_cursor_execute", fail_after_alter)

    assert inspect(legacy_requests_db).get_table_names() == ["support_request"]
    columns = inspect(legacy_requests_db).get_columns("support_request")
    assert "first_started_at" not in {column["name"] for column in columns}
    with legacy_requests_db.connect() as connection:
        assert connection.exec_driver_sql("SELECT id, description, seeded FROM support_request").all() == [
            (7, "Legacy request", 1),
        ]

    flask_module.init_db()
    with legacy_requests_db.connect() as connection:
        assert connection.exec_driver_sql("SELECT id, first_started_at FROM support_request").all() == [(7, None)]


def test_competing_transitions_keep_one_timestamp(isolated_sqlite, monkeypatch):
    from hashlib import sha256

    flask_module.init_db()
    token = "test-only-transition-token"
    db.session.add(StaffUser(
        username="transition_staff", role="staff", is_active=True,
        token_hash=sha256(token.encode()).hexdigest(),
    ))
    record = SupportRequest(**REQUEST_DATA, created_at=UTC_START - timedelta(minutes=5))
    db.session.add(record)
    db.session.commit()
    url = f"/api/requests/{record.id}{INCLUDE_START}"
    request_id = record.id
    db.session.remove()

    barrier = Barrier(2, timeout=10)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            thread_number = int(current_thread().name.rsplit("_", 1)[-1])
            return (UTC_START + timedelta(minutes=thread_number)).astimezone(tz)

    def synchronise_writes(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE support_request SET"):
            barrier.wait()

    def patch_request(_):
        with app.test_client() as browser:
            response = browser.patch(
                url, json={"status": "in progress"}, headers={"Authorization": f"Bearer {token}"}
            )
            assert response.status_code == 200
            return response.json["first_started_at"]

    monkeypatch.setattr(flask_module, "datetime", Clock)
    event.listen(isolated_sqlite, "before_cursor_execute", synchronise_writes)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(patch_request, range(2))
    finally:
        event.remove(isolated_sqlite, "before_cursor_execute", synchronise_writes)

    assert first == second
    assert first in {UTC_START.isoformat(), (UTC_START + timedelta(minutes=1)).isoformat()}
    saved = db.session.get(SupportRequest, request_id)
    assert saved.status == "in progress"
    assert saved.first_started_at.isoformat() == first
    assert db.session.query(AuditLog).filter_by(action="update", resource_id=request_id).count() == 2
