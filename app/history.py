import json
import logging
from typing import Any, Dict, List, Optional

from app.db import tenant_tx
from app.jobs import enqueue_job

logger = logging.getLogger("clinic_faq.history")


def _json(value: Optional[Dict[str, Any]]) -> Optional[str]:
    if value is None:
        return None
    return json.dumps(value, default=str)


def _state(value: Any) -> Optional[Dict[str, Any]]:
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            loaded = json.loads(value)
        except (TypeError, ValueError):
            return None
        return loaded if isinstance(loaded, dict) else None
    return None


def _summary(state: Optional[Dict[str, Any]]) -> str:
    if not state:
        return "-"
    if "question_text" in state:
        status = "enabled" if state.get("enabled") else "disabled"
        return f"{state.get('question_text') or ''} ({status})"
    title = state.get("title") or "Untitled item"
    lock = "locked" if state.get("is_locked") else "unlocked"
    body = (state.get("body") or "").strip().replace("\n", " ")
    if len(body) > 120:
        body = body[:120] + "..."
    return f"{title} · {lock}" + (f" · {body}" if body else "")


def record_change(
    conn,
    clinic_id: str,
    entity_type: str,
    entity_id: str,
    action: str,
    before_state: Optional[Dict[str, Any]] = None,
    after_state: Optional[Dict[str, Any]] = None,
    changed_by: Optional[str] = None,
) -> Optional[str]:
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO change_history
                (clinic_id, entity_type, entity_id, action, before_state, after_state, changed_by)
            VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s)
            RETURNING id;
        """, (
            clinic_id,
            entity_type,
            entity_id,
            action,
            _json(before_state),
            _json(after_state),
            changed_by,
        ))
        row = cur.fetchone()
    return str(row[0]) if row else None


def list_changes(clinic_id: str, limit: int = 100) -> List[Dict[str, Any]]:
    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, entity_type, entity_id, action, before_state, after_state,
                       changed_by, created_at
                FROM change_history
                WHERE clinic_id = %s
                ORDER BY created_at DESC
                LIMIT %s;
            """, (clinic_id, limit))
            rows = cur.fetchall()

    changes = []
    for row in rows:
        before = _state(row[4])
        after = _state(row[5])
        label_state = before or after
        changes.append({
            "id": str(row[0]),
            "entity_type": row[1],
            "entity_id": str(row[2]),
            "action": row[3],
            "before_state": before,
            "after_state": after,
            "changed_by": row[6] or "Clinic admin",
            "created_at": row[7].strftime("%Y-%m-%d %H:%M") if row[7] else "",
            "label": (
                (label_state or {}).get("title")
                or (label_state or {}).get("question_text")
                or "Removed item"
            ),
            "before_summary": _summary(before),
            "after_summary": _summary(after),
            "can_undo": before is not None,
        })
    return changes


def _knowledge_state(row) -> Dict[str, Any]:
    return {
        "type": row[1],
        "title": row[2],
        "body": row[3],
        "file_name": row[4],
        "is_locked": bool(row[5]),
        "status": row[6],
    }


def _lesson_state(row) -> Dict[str, Any]:
    return {
        "question_text": row[1],
        "bad_answer": row[2],
        "correct_answer": row[3],
        "comment": row[4],
        "enabled": bool(row[5]),
    }


def undo_change(clinic_id: str, history_id: str, changed_by: Optional[str] = None) -> bool:
    process_item_id = None
    embed_lesson = None
    lesson_id = None

    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT entity_type, entity_id, before_state
                FROM change_history
                WHERE id = %s AND clinic_id = %s;
            """, (history_id, clinic_id))
            row = cur.fetchone()
            if not row:
                raise ValueError("Change not found")

            entity_type, entity_id, before = row[0], str(row[1]), _state(row[2])
            if before is None:
                raise ValueError("This change cannot be undone")

            if entity_type == "knowledge":
                cur.execute("""
                    SELECT id, type, title, body, file_name, is_locked, status
                    FROM knowledge_items
                    WHERE id = %s AND clinic_id = %s
                    FOR UPDATE;
                """, (entity_id, clinic_id))
                current_row = cur.fetchone()
                current = _knowledge_state(current_row) if current_row else None

                if current_row:
                    cur.execute("""
                        UPDATE knowledge_items
                        SET type = %s, title = %s, body = %s, file_name = %s,
                            is_locked = %s, status = 'processing', error_message = NULL,
                            updated_at = now()
                        WHERE id = %s AND clinic_id = %s;
                    """, (
                        before.get("type") or "text",
                        before.get("title"),
                        before.get("body"),
                        before.get("file_name"),
                        bool(before.get("is_locked")),
                        entity_id,
                        clinic_id,
                    ))
                else:
                    cur.execute("""
                        INSERT INTO knowledge_items
                            (id, clinic_id, type, title, body, file_name, status, is_locked)
                        VALUES (%s, %s, %s, %s, %s, %s, 'processing', %s);
                    """, (
                        entity_id,
                        clinic_id,
                        before.get("type") or "text",
                        before.get("title"),
                        before.get("body"),
                        before.get("file_name"),
                        bool(before.get("is_locked")),
                    ))

                record_change(
                    conn, clinic_id, "knowledge", entity_id, "undo",
                    current, before, changed_by,
                )
                process_item_id = entity_id

            elif entity_type == "lesson":
                cur.execute("""
                    SELECT id, question_text, bad_answer, correct_answer, comment, enabled
                    FROM lessons
                    WHERE id = %s AND clinic_id = %s
                    FOR UPDATE;
                """, (entity_id, clinic_id))
                current_row = cur.fetchone()
                current = _lesson_state(current_row) if current_row else None

                if current_row:
                    cur.execute("""
                        UPDATE lessons
                        SET question_text = %s, bad_answer = %s, correct_answer = %s,
                            comment = %s, enabled = %s
                        WHERE id = %s AND clinic_id = %s;
                    """, (
                        before.get("question_text"),
                        before.get("bad_answer"),
                        before.get("correct_answer"),
                        before.get("comment"),
                        bool(before.get("enabled")),
                        entity_id,
                        clinic_id,
                    ))
                else:
                    cur.execute("""
                        INSERT INTO lessons
                            (id, clinic_id, question_text, bad_answer, correct_answer, comment, enabled)
                        VALUES (%s, %s, %s, %s, %s, %s, %s);
                    """, (
                        entity_id,
                        clinic_id,
                        before.get("question_text"),
                        before.get("bad_answer"),
                        before.get("correct_answer"),
                        before.get("comment"),
                        bool(before.get("enabled")),
                    ))
                    embed_lesson = before.get("question_text")
                    lesson_id = entity_id

                record_change(
                    conn, clinic_id, "lesson", entity_id, "undo",
                    current, before, changed_by,
                )

            else:
                raise ValueError("Unsupported change type")

    if process_item_id:
        enqueue_job(clinic_id, "process_item", {"item_id": process_item_id})
    if embed_lesson:
        enqueue_job(clinic_id, "embed_lesson", {
            "lesson_id": lesson_id,
            "question_text": embed_lesson,
        })

    return True
