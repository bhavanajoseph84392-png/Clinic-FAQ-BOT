import contextlib
from pathlib import Path

import pytest

import app.learning
from app.learning import format_bad_reason_counts, rate_answer


class FakeCursor:
    def __init__(self):
        self.executions = []
        self._next = None

    def execute(self, sql, params=None):
        normalized = " ".join(sql.split())
        self.executions.append((normalized, params))
        if normalized.startswith("SELECT a.id"):
            self._next = ("answer-1", "bad text", "question text", "question-1")
        elif normalized.startswith("INSERT INTO ratings"):
            self._next = ("rating-1",)
        elif normalized.startswith("INSERT INTO lessons"):
            self._next = ("lesson-1",)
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


def use_fake_db(monkeypatch, cursor):
    @contextlib.contextmanager
    def fake_tenant_tx(_clinic_id):
        yield FakeConnection(cursor)

    monkeypatch.setattr(app.learning, "tenant_tx", fake_tenant_tx)
    monkeypatch.setattr(app.learning, "enqueue_job", lambda *args, **kwargs: None)


def test_admin_bad_rating_saves_selected_reason(monkeypatch):
    cursor = FakeCursor()
    use_fake_db(monkeypatch, cursor)

    rate_answer("clinic-1", "answer-1", "bad", correct_answer="Correct text", reason="wrong")

    insert_sql, insert_params = next(
        execution for execution in cursor.executions
        if execution[0].startswith("INSERT INTO ratings")
    )
    assert "bad_reason" in insert_sql
    assert insert_params[2] == "bad"
    assert insert_params[-1] == "wrong"


def test_bad_rating_requires_a_known_reason():
    with pytest.raises(ValueError) as exc:
        rate_answer("clinic-1", "answer-1", "bad", correct_answer="Correct text")

    assert "requires a reason" in str(exc.value)


def test_bad_reason_counts_are_initialised_and_increment():
    rows = [("wrong", 3), ("unclear", 1)]
    assert format_bad_reason_counts(rows) == {
        "wrong": 3,
        "incomplete": 0,
        "unclear": 1,
    }


def test_bad_reason_migration_only_adds_new_column():
    migration = (
        Path(__file__).resolve().parent.parent / "migrations" / "012_bad_rating_reasons.sql"
    ).read_text(encoding="utf-8")

    assert "ADD COLUMN IF NOT EXISTS bad_reason" in migration
    assert "'wrong', 'incomplete', 'unclear'" in migration
