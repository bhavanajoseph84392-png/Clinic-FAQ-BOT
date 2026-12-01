import json
import logging
import re
from html import escape
from typing import Any, Dict, List, Optional

from app.db import tenant_tx
from app.jobs import enqueue_job
from app.privacy import mask_contacts
from app.validation import is_valid_email

logger = logging.getLogger("clinic_faq.appointments")

BOOKING_PROMPTS = {
    "name": "Sure, I can help with an appointment request. What is your full name?",
    "phone": "Thank you. What phone number should the clinic use to reach you?",
    "preferred_time": "What day and time would you prefer for your visit?",
}

_BOOKING_PATTERN = re.compile(
    r"\b(book|booking|schedule|make|request)\b[^.?!]{0,40}\b(appointment|visit)\b",
    re.IGNORECASE,
)


def is_booking_request(text: str) -> bool:
    return _BOOKING_PATTERN.search(text or "") is not None


def _load_draft(clinic_id: str, session_id: str) -> Optional[Dict[str, Any]]:
    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT booking_state FROM patient_sessions WHERE id = %s AND clinic_id = %s;",
                (session_id, clinic_id),
            )
            row = cur.fetchone()
    if not row or not row[0]:
        return None
    value = row[0]
    if isinstance(value, dict):
        return value
    try:
        loaded = json.loads(value)
    except (TypeError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _save_draft(clinic_id: str, session_id: str, draft: Dict[str, Any]) -> None:
    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE patient_sessions SET booking_state = %s WHERE id = %s AND clinic_id = %s;",
                (json.dumps(draft), session_id, clinic_id),
            )


def _reply(answer: str, appointment_id: Optional[str] = None) -> Dict[str, Any]:
    result = {
        "answer": answer,
        "kind": "appointment",
        "source_title": "Appointment request",
    }
    if appointment_id:
        result["appointment_id"] = appointment_id
    return result


def start_booking(clinic_id: str, session_id: str) -> Dict[str, Any]:
    _save_draft(
        clinic_id,
        session_id,
        {"step": "name", "name": None, "phone": None, "preferred_time": None},
    )
    return _reply(BOOKING_PROMPTS["name"])


def handle_booking_message(clinic_id: str, session: Dict[str, Any], text: str) -> Optional[Dict[str, Any]]:
    draft = _load_draft(clinic_id, session["id"])
    if not draft:
        return None

    step = draft.get("step")
    if step not in BOOKING_PROMPTS:
        return None

    cleaned = " ".join((text or "").split())
    if not cleaned:
        return _reply(BOOKING_PROMPTS[step])

    if step == "phone" and not re.search(r"\d", cleaned):
        return _reply("Please share a phone number that includes digits.")

    draft[step] = cleaned

    if step == "name":
        draft["step"] = "phone"
        _save_draft(clinic_id, session["id"], draft)
        return _reply(BOOKING_PROMPTS["phone"])

    if step == "phone":
        draft["step"] = "preferred_time"
        _save_draft(clinic_id, session["id"], draft)
        return _reply(BOOKING_PROMPTS["preferred_time"])

    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO appointments
                    (clinic_id, name, phone, preferred_time, status, patient_email, session_id)
                VALUES (%s, %s, %s, %s, 'pending', %s, %s)
                RETURNING id;
            """, (
                clinic_id,
                draft.get("name"),
                draft.get("phone"),
                cleaned,
                session.get("email"),
                session.get("id"),
            ))
            appointment_id = cur.fetchone()[0]
            cur.execute(
                "UPDATE patient_sessions SET booking_state = NULL WHERE id = %s AND clinic_id = %s;",
                (session["id"], clinic_id),
            )

    return _reply(
        f"Thank you, {draft.get('name')}. Your appointment request for {cleaned} "
        "has been sent to the clinic. We will confirm it by email.",
        str(appointment_id),
    )


def list_appointments(clinic_id: str) -> List[Dict[str, Any]]:
    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, name, phone, preferred_time, status, patient_email, created_at
                FROM appointments
                WHERE clinic_id = %s
                ORDER BY created_at DESC;
            """, (clinic_id,))
            rows = cur.fetchall()

    return [
        {
            "id": str(row[0]),
            "name": row[1],
            "phone": mask_contacts(row[2]) if row[2] else "",
            "preferred_time": row[3],
            "status": row[4],
            "patient_email": mask_contacts(row[5]) if row[5] else "",
            "created_at": row[6].strftime("%Y-%m-%d %H:%M") if row[6] else "",
        }
        for row in rows
    ]


def confirm_appointment(clinic_id: str, appointment_id: str) -> bool:
    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, name, phone, preferred_time, status, patient_email
                FROM appointments
                WHERE id = %s AND clinic_id = %s
                FOR UPDATE;
            """, (appointment_id, clinic_id))
            row = cur.fetchone()
            if not row:
                raise ValueError("Appointment not found")

            _, name, _phone, preferred_time, status, patient_email = row
            if status == "confirmed":
                return False

            cur.execute(
                "UPDATE appointments SET status = 'confirmed' WHERE id = %s AND clinic_id = %s;",
                (appointment_id, clinic_id),
            )

    if patient_email and is_valid_email(patient_email):
        html_body = (
            f"<p>Dear {escape(name or 'Patient')},</p>"
            f"<p>Your appointment request for <strong>{escape(preferred_time)}</strong> "
            "has been confirmed.</p>"
            "<p>Best regards,<br>Clinic Team</p>"
        )
        enqueue_job(clinic_id, "send_email", {
            "to_email": patient_email,
            "subject": "Appointment confirmed",
            "html_body": html_body,
        })

    return True
