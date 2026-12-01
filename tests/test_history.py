import contextlib
import json
from datetime import datetime
from pathlib import Path

import app.history as history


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
