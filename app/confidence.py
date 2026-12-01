import logging
from typing import Any, Dict, Optional

from app.db import tenant_tx
from app.prompts import FALLBACK_MESSAGE

logger = logging.getLogger("clinic_faq.confidence")

DEFAULT_CONFIDENCE_LIMIT = 70


def get_confidence_limit(clinic_id: str) -> int:
    try:
        with tenant_tx(clinic_id) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT confidence_limit FROM clinics WHERE id = %s;",
                    (clinic_id,),
                )
                row = cur.fetchone()
    except Exception as exc:
        logger.warning("Confidence limit lookup failed for clinic %s: %s", clinic_id, exc)
        return DEFAULT_CONFIDENCE_LIMIT

    if row and row[0] is not None:
        return int(row[0])
    return DEFAULT_CONFIDENCE_LIMIT


def confidence_percent(result: Dict[str, Any]) -> Optional[int]:
    value = result.get("confidence")
    if value is None:
        return None
    try:
        percent = int(round(float(value) * 100))
    except (TypeError, ValueError):
        return None
    return max(0, min(100, percent))


def apply_confidence_limit(result: Dict[str, Any], limit: int) -> Dict[str, Any]:
    if result.get("kind") == "fallback":
        return result

    percent = confidence_percent(result)
    if percent is not None and percent < limit:
        return {
            **result,
            "answer": FALLBACK_MESSAGE,
            "kind": "fallback",
            "source_title": None,
        }
    return result
