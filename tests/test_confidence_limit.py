import asyncio
import contextlib
import json
from pathlib import Path

import app.chat
import app.main
from app.confidence import apply_confidence_limit, confidence_percent
from app.prompts import FALLBACK_MESSAGE

CLINIC_ID = "11111111-1111-1111-1111-111111111111"
SESSION_ID = "22222222-2222-2222-2222-222222222222"


class FakeCursor:
    def __init__(self):
        self.executions = []
        self._next = None

    def execute(self, sql, params=None):
        normalized = " ".join(sql.split())
        self.executions.append((normalized, params))
        if normalized.startswith("INSERT INTO questions"):
            self._next = ("question-1",)
        elif normalized.startswith("INSERT INTO answers"):
            self._next = ("answer-1",)
        else:
            self._next = None

    def fetchone(self):
        return self._next

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class FakeConnection:
    def __init__(self, cursor):
        self.cursor_obj = cursor

    def cursor(self):
        return self.cursor_obj


class FakeRequest:
    headers = {"content-type": "application/json"}

    def __init__(self, payload):
        self.payload = payload

    async def json(self):
        return self.payload


def test_confidence_similarity_converts_to_percent():
    assert confidence_percent({"confidence": 0.756}) == 76
    assert confidence_percent({"confidence": 1.0}) == 100
    assert confidence_percent({"confidence": None}) is None


def test_low_confidence_becomes_clinic_reply_and_high_confidence_does_not():
    low = {
        "answer": "An unsure answer",
        "kind": "ai",
        "source_title": "Clinic",
        "confidence": 0.42,
    }
    limited = apply_confidence_limit(low, 70)

    assert limited["kind"] == "fallback"
    assert limited["answer"] == FALLBACK_MESSAGE
    assert limited["confidence"] == 0.42

    high = {**low, "confidence": 0.95}
    assert apply_confidence_limit(high, 70)["kind"] == "ai"


def test_answer_below_limit_goes_to_pending_in_chat(monkeypatch):
    cursor = FakeCursor()

    @contextlib.contextmanager
    def fake_tenant_tx(_clinic_id):
        yield FakeConnection(cursor)

    monkeypatch.setattr(app.chat, "tenant_tx", fake_tenant_tx)
    monkeypatch.setattr(
        app.chat,
        "resolve_patient_session",
        lambda _request, _slug: (
            {"id": CLINIC_ID, "name": "Clinic", "contact_email": None},
            {
                "id": SESSION_ID,
                "clinic_id": CLINIC_ID,
                "name": "Pat",
                "email": "pat@example.com",
            },
        ),
    )
    monkeypatch.setattr(app.chat, "get_confidence_limit", lambda _clinic_id: 70)
    monkeypatch.setattr(app.chat, "mentions_urgent_symptom", lambda _text: False)
    monkeypatch.setattr(
        app.chat,
        "answer_question",
        lambda _clinic_id, _question: {
            "answer": "An unsure answer",
            "kind": "ai",
            "source_chunk_ids": [],
            "source_title": "Clinic",
            "lesson_id": None,
            "confidence": 0.42,
            "tokens_in": 1,
            "tokens_out": 1,
        },
    )

    response = asyncio.run(
        app.chat.handle_patient_message(FakeRequest({"text": "When are you open?"}), "demo")
    )
    body = json.loads(response.body)

    assert body["text"] == FALLBACK_MESSAGE
    assert body["kind"] == "fallback"

    question_sql, question_params = next(
        execution for execution in cursor.executions
        if execution[0].startswith("INSERT INTO questions")
    )
    assert "INSERT INTO questions" in question_sql
    assert question_params[5] == "pending"


def test_saving_settings_stores_confidence_limit(monkeypatch):
    class SettingsCursor:
        def __init__(self):
            self.calls = []

        def execute(self, sql, params=None):
            self.calls.append((" ".join(sql.split()), params))

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    cursor = SettingsCursor()

    @contextlib.contextmanager
    def fake_tenant_tx(_clinic_id):
        yield FakeConnection(cursor)

    monkeypatch.setattr(app.main, "tenant_tx", fake_tenant_tx)
    monkeypatch.setattr(app.main, "_get_admin_clinic", lambda _admin: {"id": "clinic-1"})

    asyncio.run(
        app.main.save_clinic_settings(
            phone="",
            emergency_number="",
            opening_time="",
            closing_time="",
            confidence_limit="75",
            admin={"clinic_id": "clinic-1"},
        )
    )

    assert any(
        "confidence_limit = %s" in sql and params == (75, "clinic-1")
        for sql, params in cursor.calls
    )


def test_confidence_limit_migration_defaults_to_70():
    migration = (
        Path(__file__).resolve().parent.parent / "migrations" / "013_confidence_limit.sql"
    ).read_text(encoding="utf-8")

    assert "ADD COLUMN IF NOT EXISTS confidence_limit" in migration
    assert "DEFAULT 70" in migration
