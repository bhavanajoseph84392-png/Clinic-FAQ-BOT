import contextlib
import json
from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient

import app.auth
import app.history as history
import app.main


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._next = None

    def execute(self, sql, params=None):
        normalized = " ".join(sql.split())
        if normalized.startswith("SELECT entity_type, entity_id, before_state FROM change_history"):
            record = self.db["history"].get(params[0])
            self._next = (
                (record["entity_type"], record["entity_id"], json.dumps(record["before_state"]))
                if record else None
            )
        elif normalized.startswith("SELECT id, entity_type, entity_id, action"):
            self._next = None
        elif normalized.startswith("SELECT id, type, title, body, file_name, is_locked, status"):
            self._next = self.db["knowledge_row"]()
        elif normalized.startswith("UPDATE knowledge_items SET type"):
            self.db["knowledge"].update({
                "type": params[0],
                "title": params[1],
                "body": params[2],
                "file_name": params[3],
                "is_locked": params[4],
                "status": "processing",
            })
        elif normalized.startswith("INSERT INTO knowledge_items"):
            self.db["knowledge"] = {
                "id": params[0],
                "clinic_id": params[1],
                "type": params[2],
                "title": params[3],
                "body": params[4],
                "file_name": params[5],
                "is_locked": params[6],
                "status": "processing",
            }
        elif normalized.startswith("SELECT id, question_text"):
            self._next = self.db["lesson_row"]()
        elif normalized.startswith("UPDATE lessons SET question_text"):
            self.db["lesson"].update({
                "question_text": params[0],
                "bad_answer": params[1],
                "correct_answer": params[2],
                "comment": params[3],
                "enabled": params[4],
            })
        elif normalized.startswith("INSERT INTO lessons"):
            self.db["lesson"] = {
                "id": params[0],
                "clinic_id": params[1],
                "question_text": params[2],
                "bad_answer": params[3],
                "correct_answer": params[4],
                "comment": params[5],
                "enabled": params[6],
            }
        elif normalized.startswith("INSERT INTO change_history"):
            self.db["history_inserts"].append(params)
            self._next = ("history-undo-1",)

    def fetchone(self):
        return self._next

    def fetchall(self):
        return self.db.get("history_rows", [])

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class FakeConnection:
    def __init__(self, db):
        self.db = db

    def cursor(self):
        return FakeCursor(self.db)


def use_fake_db(monkeypatch, db):
    @contextlib.contextmanager
    def fake_tenant_tx(_clinic_id):
        yield FakeConnection(db)

    monkeypatch.setattr(history, "tenant_tx", fake_tenant_tx)


def make_db():
    db = {
        "history": {},
        "history_inserts": [],
        "history_rows": [],
        "knowledge": None,
        "lesson": None,
        "knowledge_row": lambda: (
            (
                db["knowledge"]["id"],
                db["knowledge"]["type"],
                db["knowledge"]["title"],
                db["knowledge"]["body"],
                db["knowledge"]["file_name"],
                db["knowledge"]["is_locked"],
                db["knowledge"]["status"],
            )
            if db["knowledge"] else None
        ),
        "lesson_row": lambda: (
            (
                db["lesson"]["id"],
                db["lesson"]["question_text"],
                db["lesson"]["bad_answer"],
                db["lesson"]["correct_answer"],
                db["lesson"]["comment"],
                db["lesson"]["enabled"],
            )
            if db["lesson"] else None
        ),
    }
    return db


def test_record_change_writes_states_as_json(monkeypatch):
    db = make_db()
    result = history.record_change(
        FakeConnection(db), "clinic-1", "knowledge", "item-1", "edit",
        {"title": "Old"}, {"title": "New"}, "owner@example.com",
    )

    assert result == "history-undo-1"
    params = db["history_inserts"][0]
    assert params[3] == "edit"
    assert json.loads(params[4]) == {"title": "Old"}
    assert json.loads(params[5]) == {"title": "New"}
    assert params[6] == "owner@example.com"


def test_undo_knowledge_edit_restores_old_content_and_records_undo(monkeypatch):
    db = make_db()
    db["history"]["history-1"] = {
        "entity_type": "knowledge",
        "entity_id": "item-1",
        "before_state": {
            "type": "text",
            "title": "Old title",
            "body": "Old body",
            "file_name": None,
            "is_locked": True,
        },
    }
    db["knowledge"] = {
        "id": "item-1",
        "type": "text",
        "title": "New title",
        "body": "New body",
        "file_name": None,
        "is_locked": False,
        "status": "ready",
    }
    use_fake_db(monkeypatch, db)
    jobs = []
    monkeypatch.setattr(history, "enqueue_job", lambda *args: jobs.append(args))

    assert history.undo_change("clinic-1", "history-1", "owner@example.com") is True

    assert db["knowledge"]["title"] == "Old title"
    assert db["knowledge"]["body"] == "Old body"
    assert db["knowledge"]["is_locked"] is True
    assert db["knowledge"]["status"] == "processing"

    undo_params = db["history_inserts"][0]
    assert undo_params[3] == "undo"
    assert json.loads(undo_params[4])["title"] == "New title"
    assert json.loads(undo_params[5])["title"] == "Old title"
    assert jobs == [("clinic-1", "process_item", {"item_id": "item-1"})]


def test_undo_knowledge_delete_reinserts_item_and_reprocesses(monkeypatch):
    db = make_db()
    db["history"]["history-2"] = {
        "entity_type": "knowledge",
        "entity_id": "item-2",
        "before_state": {
            "type": "price_list",
            "title": "Prices",
            "body": "Consultation 100",
            "file_name": "prices.csv",
            "is_locked": False,
        },
    }
    use_fake_db(monkeypatch, db)
    jobs = []
    monkeypatch.setattr(history, "enqueue_job", lambda *args: jobs.append(args))

    assert history.undo_change("clinic-1", "history-2") is True

    assert db["knowledge"]["id"] == "item-2"
    assert db["knowledge"]["type"] == "price_list"
    assert db["knowledge"]["title"] == "Prices"
    assert db["knowledge"]["status"] == "processing"
    assert jobs == [("clinic-1", "process_item", {"item_id": "item-2"})]


def test_undo_lesson_toggle_restores_enabled_state(monkeypatch):
    db = make_db()
    db["history"]["history-3"] = {
        "entity_type": "lesson",
        "entity_id": "lesson-1",
        "before_state": {
            "question_text": "Do you park?",
            "bad_answer": "No",
            "correct_answer": "Yes, behind the building",
            "comment": None,
            "enabled": True,
        },
    }
    db["lesson"] = {
        "id": "lesson-1",
        "question_text": "Do you park?",
        "bad_answer": "No",
        "correct_answer": "Yes, behind the building",
        "comment": None,
        "enabled": False,
    }
    use_fake_db(monkeypatch, db)
    jobs = []
    monkeypatch.setattr(history, "enqueue_job", lambda *args: jobs.append(args))

    assert history.undo_change("clinic-1", "history-3") is True

    assert db["lesson"]["enabled"] is True
    assert db["history_inserts"][0][3] == "undo"
    assert jobs == []


def test_list_changes_includes_undo_availability():
    db = make_db()
    db["history_rows"] = [
        (
            "history-1", "knowledge", "item-1", "edit",
            {"title": "Old title", "body": "Old body", "is_locked": False},
            {"title": "New title", "body": "New body", "is_locked": False},
            "owner@example.com", datetime(2026, 1, 2, 10, 30),
        )
    ]

    @contextlib.contextmanager
    def fake_tenant_tx(_clinic_id):
        yield FakeConnection(db)

    original = history.tenant_tx
    history.tenant_tx = fake_tenant_tx
    try:
        changes = history.list_changes("clinic-1")
    finally:
        history.tenant_tx = original

    assert changes[0]["label"] == "Old title"
    assert changes[0]["can_undo"] is True
    assert changes[0]["created_at"] == "2026-01-02 10:30"
    assert "Old body" in changes[0]["before_summary"]


def test_change_history_migration_has_tenant_isolation_and_states():
    migration = (
        Path(__file__).resolve().parent.parent / "migrations" / "016_change_history.sql"
    ).read_text(encoding="utf-8")

    assert "CREATE TABLE IF NOT EXISTS change_history" in migration
    assert "before_state jsonb" in migration
    assert "after_state jsonb" in migration
    assert "ENABLE ROW LEVEL SECURITY" in migration
    assert "GRANT SELECT, INSERT ON change_history TO app_user" in migration


class MemoryDB:
    def __init__(self):
        self.clinics = []
        self.knowledge_items = []
        self.change_history = []


class MemoryCursor:
    def __init__(self, db):
        self.db = db
        self._result = None

    def execute(self, sql, params=None):
        params = params or ()
        sql_norm = " ".join(sql.split()).lower()
        self._result = None

        if "from change_history h" in sql_norm and "join knowledge_items k" in sql_norm:
            history_id, clinic_id = params[0], params[1]
            for change in self.db.change_history:
                if (
                    str(change["id"]) == str(history_id)
                    and str(change["clinic_id"]) == str(clinic_id)
                    and change["entity_type"] == "knowledge"
                ):
                    for item in self.db.knowledge_items:
                        if (
                            str(item["id"]) == str(change["entity_id"])
                            and str(item["clinic_id"]) == str(clinic_id)
                        ):
                            self._result = (item["is_locked"],)
                            return
            return

        if sql_norm.startswith("select entity_type, entity_id, before_state from change_history"):
            history_id, clinic_id = params[0], params[1]
            for change in self.db.change_history:
                if str(change["id"]) == str(history_id) and str(change["clinic_id"]) == str(clinic_id):
                    self._result = (
                        change["entity_type"],
                        str(change["entity_id"]),
                        json.dumps(change["before_state"]),
                    )
                    return
            return

        if sql_norm.startswith("select id, type, title, body, file_name, is_locked, status from knowledge_items"):
            entity_id, clinic_id = params[0], params[1]
            for item in self.db.knowledge_items:
                if str(item["id"]) == str(entity_id) and str(item["clinic_id"]) == str(clinic_id):
                    self._result = (
                        item["id"],
                        item["type"],
                        item["title"],
                        item["body"],
                        item["file_name"],
                        item["is_locked"],
                        item["status"],
                    )
                    return
            return

        if sql_norm.startswith("update knowledge_items"):
            entity_id, clinic_id = params[5], params[6]
            for item in self.db.knowledge_items:
                if str(item["id"]) == str(entity_id) and str(item["clinic_id"]) == str(clinic_id):
                    item["type"] = params[0]
                    item["title"] = params[1]
                    item["body"] = params[2]
                    item["file_name"] = params[3]
                    item["is_locked"] = params[4]
                    item["status"] = "processing"
            return

        if sql_norm.startswith("insert into knowledge_items"):
            self.db.knowledge_items.append({
                "id": params[0],
                "clinic_id": params[1],
                "type": params[2],
                "title": params[3],
                "body": params[4],
                "file_name": params[5],
                "is_locked": params[6],
                "status": "processing",
            })
            return

        if sql_norm.startswith("insert into change_history"):
            self.db.change_history.append({
                "clinic_id": params[0],
                "entity_type": params[1],
                "entity_id": params[2],
                "action": params[3],
                "before_state": json.loads(params[4]) if params[4] else None,
                "after_state": json.loads(params[5]) if params[5] else None,
                "changed_by": params[6],
            })
            self._result = ("history-undo-1",)
            return

    def fetchone(self):
        return self._result

    def fetchall(self):
        return []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class MemoryConnection:
    def __init__(self, db):
        self.db = db

    def cursor(self):
        return MemoryCursor(self.db)


def test_receptionist_cannot_undo_change_to_locked_answer(monkeypatch):
    clinic_id = "clinic-1"
    item_id = "item-1"
    history_id = "history-1"

    db = MemoryDB()
    db.clinics.append({
        "id": clinic_id,
        "name": "Test Clinic",
        "slug": "test-clinic",
        "contact_email": "owner@example.com",
    })
    db.knowledge_items.append({
        "id": item_id,
        "clinic_id": clinic_id,
        "type": "text",
        "title": "Locked answer",
        "body": "Always open 9-5.",
        "file_name": None,
        "is_locked": True,
        "status": "ready",
    })
    db.change_history.append({
        "id": history_id,
        "clinic_id": clinic_id,
        "entity_type": "knowledge",
        "entity_id": item_id,
        "action": "edit",
        "before_state": {
            "type": "text",
            "title": "Locked answer",
            "body": "Old body",
            "file_name": None,
            "is_locked": True,
        },
        "after_state": {
            "type": "text",
            "title": "Locked answer",
            "body": "Always open 9-5.",
            "file_name": None,
            "is_locked": True,
        },
        "changed_by": "owner@example.com",
    })

    @contextlib.contextmanager
    def fake_tenant_tx(_clinic_id):
        yield MemoryConnection(db)

    monkeypatch.setattr(app.main, "tenant_tx", fake_tenant_tx)
    monkeypatch.setattr(history, "tenant_tx", fake_tenant_tx)
    monkeypatch.setattr(history, "enqueue_job", lambda *args, **kwargs: None)

    client = TestClient(app.main.app)

    def sign_in(*, admin_id, email, role):
        client.cookies.set(
            app.auth.COOKIE_NAME,
            app.auth.create_admin_session_cookie_value(admin_id, clinic_id, email, role),
        )

    sign_in(admin_id="receptionist-1", email="receptionist@example.com", role="receptionist")
    receptionist_response = client.post(
        f"/admin/history/{history_id}/undo", follow_redirects=False
    )

    assert receptionist_response.status_code == 403
    assert receptionist_response.json()["detail"] == "Receptionists cannot undo changes to locked answers."

    sign_in(admin_id="owner-1", email="owner@example.com", role="owner")
    owner_response = client.post(
        f"/admin/history/{history_id}/undo", follow_redirects=False
    )

    assert owner_response.status_code != 403
