import asyncio
import contextlib

import pytest
from fastapi import HTTPException

import app.auth
import app.main


class FakeCursor:
    def __init__(self, row=None):
        self.row = row

    def execute(self, _sql, _params=None):
        pass

    def fetchone(self):
        return self.row

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class FakeConnection:
    def __init__(self, row=None):
        self.cursor_obj = FakeCursor(row)

    def cursor(self):
        return self.cursor_obj


def test_receptionist_can_reply_to_a_pending_question(monkeypatch):
    calls = []
    monkeypatch.setattr(
        app.main,
        "reply_to_pending_question",
        lambda clinic_id, question_id, text: calls.append((clinic_id, question_id, text)),
    )

    response = asyncio.run(
        app.main.reply_pending(
            "question-1",
            reply_text="Please come in at 10 AM.",
            save_as_faq="",
            admin={"clinic_id": "clinic-1", "role": "receptionist"},
        )
    )

    assert calls == [("clinic-1", "question-1", "Please come in at 10 AM.")]
    assert response.headers["location"] == "/admin/pending?status=resolved"


def test_require_owner_refuses_receptionist_and_allows_owner():
    with pytest.raises(HTTPException) as exc:
        asyncio.run(app.auth.require_owner({"clinic_id": "clinic-1", "role": "receptionist"}))

    assert exc.value.status_code == 403
    assert asyncio.run(
        app.auth.require_owner({"clinic_id": "clinic-1", "role": "owner"})
    )["role"] == "owner"


def test_settings_and_api_pages_require_owner_dependency():
    wanted = {"/admin/settings", "/admin/api"}
    checked = set()

    for route in app.main.app.routes:
        if getattr(route, "path", None) in wanted and "GET" in (route.methods or set()):
            dependency_calls = {dep.call for dep in route.dependant.dependencies}
            assert app.auth.require_owner in dependency_calls
            checked.add(route.path)

    assert checked == wanted


def test_receptionist_cannot_edit_a_locked_answer(monkeypatch):
    @contextlib.contextmanager
    def fake_tenant_tx(_clinic_id):
        yield FakeConnection((True,))

    monkeypatch.setattr(app.main, "tenant_tx", fake_tenant_tx)
    monkeypatch.setattr(app.main, "enqueue_job", lambda *args, **kwargs: None)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            app.main.edit_knowledge(
                "item-1",
                title="New title",
                body="New body",
                is_locked="on",
                admin={"clinic_id": "clinic-1", "role": "receptionist"},
            )
        )

    assert exc.value.status_code == 403
