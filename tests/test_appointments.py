import contextlib
import json
from pathlib import Path

import app.appointments as appointments


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._next = None

    def execute(self, sql, params=None):
        normalized = " ".join(sql.split())
        if normalized.startswith("SELECT booking_state"):
            self._next = (self.db["drafts"].get(params[0]),)
        elif normalized.startswith("UPDATE patient_sessions SET booking_state = %s"):
            session_id, raw = params[1], params[0]
            if raw is None:
                self.db["drafts"].pop(session_id, None)
            else:
                self.db["drafts"][session_id] = json.loads(raw)
        elif normalized.startswith("INSERT INTO appointments"):
            self.db["inserted"].append(params)
            self._next = ("appointment-1",)
        elif normalized.startswith("UPDATE patient_sessions SET booking_state = NULL"):
            self.db["drafts"].pop(params[0], None)
        elif normalized.startswith("SELECT id, name, phone"):
            self._next = self.db.get("confirm_row")
        elif normalized.startswith("UPDATE appointments SET status = 'confirmed'"):
            self.db["status_updates"].append(params)
            row = self.db.get("confirm_row")
            if row:
                self.db["confirm_row"] = row[:4] + ("confirmed",) + row[5:]
        else:
            self._next = None

    def fetchone(self):
        return self._next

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

    monkeypatch.setattr(appointments, "tenant_tx", fake_tenant_tx)


def test_booking_flow_saves_request_with_name_phone_and_preferred_time(monkeypatch):
    db = {"drafts": {}, "inserted": [], "status_updates": [], "confirm_row": None}
    use_fake_db(monkeypatch, db)
    session = {
        "id": "session-1",
        "clinic_id": "clinic-1",
        "name": "Pat",
        "email": "pat@example.com",
    }

    assert appointments.is_booking_request("I want to book a visit")
    first = appointments.start_booking("clinic-1", "session-1")
    assert first["kind"] == "appointment"

    second = appointments.handle_booking_message("clinic-1", session, "Pat Patient")
    assert "phone" in second["answer"].lower()

    third = appointments.handle_booking_message("clinic-1", session, "+91 9876543210")
    assert "day and time" in third["answer"].lower()

    fourth = appointments.handle_booking_message("clinic-1", session, "Tuesday 10 AM")
    assert fourth["kind"] == "appointment"
    assert db["inserted"] == [
        (
            "clinic-1",
            "Pat Patient",
            "+91 9876543210",
            "Tuesday 10 AM",
            "pat@example.com",
            "session-1",
        )
    ]
    assert db["drafts"] == {}


def test_confirm_changes_status_and_queues_exactly_one_email(monkeypatch):
    db = {
        "drafts": {},
        "inserted": [],
        "status_updates": [],
        "confirm_row": (
            "appointment-1",
            "Pat Patient",
            "+91 9876543210",
            "Tuesday 10 AM",
            "pending",
            "pat@example.com",
        ),
    }
    use_fake_db(monkeypatch, db)
    jobs = []
    monkeypatch.setattr(
        appointments,
        "enqueue_job",
        lambda clinic_id, job_type, payload: jobs.append((clinic_id, job_type, payload)),
    )

    assert appointments.confirm_appointment("clinic-1", "appointment-1") is True
    assert db["status_updates"] == [("appointment-1", "clinic-1")]
    assert len(jobs) == 1
    assert jobs[0][1] == "send_email"
    assert jobs[0][2]["to_email"] == "pat@example.com"

    assert appointments.confirm_appointment("clinic-1", "appointment-1") is False
    assert len(jobs) == 1


def test_non_booking_question_is_not_a_booking_request():
    assert appointments.is_booking_request("What are your opening hours?") is False


def test_appointments_migration_has_required_columns():
    migration = (
        Path(__file__).resolve().parent.parent / "migrations" / "015_appointments.sql"
    ).read_text(encoding="utf-8")

    for column in ("clinic_id", "name", "phone", "preferred_time", "status", "created_at"):
        assert column in migration
    assert "status IN ('pending', 'confirmed')" in migration
