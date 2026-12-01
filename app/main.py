import re
import os
import csv
import io
from datetime import datetime
from contextlib import asynccontextmanager
from typing import Optional
from fastapi import FastAPI, Request, Form, UploadFile, File, HTTPException, Depends, status, Response
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.config import settings
from app.db import get_db, tenant_tx, get_pool, close_pool
from app.auth import (
    hash_password, verify_password, create_admin_session_cookie_value,
    require_admin, require_owner, get_current_admin_optional, COOKIE_NAME, SESSION_MAX_AGE
)
from app.tenancy import resolve_clinic_by_slug, resolve_patient_session
from app.knowledge import extract_text_from_pdf, chunk_text, chunk_price_list
from app.jobs import start_worker, stop_worker, enqueue_job, is_private_or_local_url
from app.pending import get_pending_questions, reply_to_pending_question, add_reply_to_knowledge
from app.learning import rate_answer, list_lessons, toggle_lesson, delete_lesson, ask_again, get_analytics
from app.api_v1 import router as api_router, generate_clinic_api_key
from app.chat import router as chat_router
from app.embed import router as embed_router
from app.privacy import mask_contacts
from app.validation import is_valid_email
from app.scheduled import send_weekly_summary
from app.appointments import list_appointments, confirm_appointment
from app.history import record_change, list_changes, undo_change

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: start background jobs worker
    start_worker()
    yield
    # Shutdown: stop worker and close pool
    stop_worker()
    close_pool()

app = FastAPI(
    title="Clinic FAQ Bot API",
    description="Multi-tenant AI patient FAQ platform with strict Row-Level Security, RAG grounding, and continuous lesson learning.",
    version="1.0.0",
    docs_url="/docs",
    openapi_url="/api/openapi.json",
    lifespan=lifespan
)

# Static & Templates
app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = Jinja2Templates(directory="app/templates")

# Mount API & Chat Routers
app.include_router(api_router)
app.include_router(chat_router)
app.include_router(embed_router)

# Security Headers Middleware
@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    if re.fullmatch(r"/embed/[^/]+", request.url.path):
        if "X-Frame-Options" in response.headers:
            del response.headers["X-Frame-Options"]
        response.headers["Content-Security-Policy"] = "frame-ancestors *"
    else:
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response

# Login Rate Limiting (in-memory tracking)
_login_attempts: dict = {}

def check_login_rate_limit(ip_or_email: str):
    import time
    now = time.time()
    attempts = _login_attempts.get(ip_or_email, [])
    # Keep attempts from last 300 seconds
    attempts = [t for t in attempts if now - t < 300]
    _login_attempts[ip_or_email] = attempts
    if len(attempts) >= 5:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Please wait 5 minutes before trying again."
        )

def record_failed_login(ip_or_email: str):
    import time
    attempts = _login_attempts.get(ip_or_email, [])
    attempts.append(time.time())
    _login_attempts[ip_or_email] = attempts

def clear_login_attempts(ip_or_email: str):
    _login_attempts.pop(ip_or_email, None)

def generate_slug(name: str) -> str:
    """Generates a URL-safe lowercase slug from a clinic name."""
    clean = re.sub(r"[^a-zA-Z0-9]+", "-", name).strip("-").lower()
    return clean or "clinic"

# ----------------- Public Home & Health -----------------

@app.get("/healthz", tags=["System"])
async def health_check():
    return {"status": "ok", "app": "clinic-faq-bot", "model": settings.ANSWER_MODEL}

@app.get("/", response_class=HTMLResponse)
async def home_page(request: Request):
    return templates.TemplateResponse("home.html", {"request": request})

# ----------------- Auth: Signup, Login, Logout -----------------

@app.get("/signup", response_class=HTMLResponse)
async def signup_get(request: Request):
    return templates.TemplateResponse("signup.html", {"request": request, "error": None})

@app.post("/signup", response_class=HTMLResponse)
async def signup_post(
    request: Request,
    response: Response,
    name: str = Form(...),
    email: str = Form(...),
    password: str = Form(...)
):
    name = name.strip()
    email = email.strip().lower()
    
    if len(password) < 8:
        return templates.TemplateResponse("signup.html", {"request": request, "error": "Password must be at least 8 characters long."})

    base_slug = generate_slug(name)
    slug = base_slug
    pwd_hash = hash_password(password)

    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                # Handle potential slug collisions by suffixing
                counter = 1
                while True:
                    cur.execute("SELECT clinic_slug_exists(%s);", (slug,))
                    if not cur.fetchone()[0]:
                        break
                    slug = f"{base_slug}-{counter}"
                    counter += 1

                # Check if email is already taken
                cur.execute("SELECT admin_email_exists(%s);", (email,))
                if cur.fetchone()[0]:
                    return templates.TemplateResponse("signup.html", {"request": request, "error": "An account with this email already exists."})

                # Create clinic and owner via SECURITY DEFINER SQL function
                cur.execute("SELECT create_clinic(%s, %s, %s, %s);", (name, slug, email, pwd_hash))
                created = cur.fetchone()[0]
                clinic_id = created["clinic_id"]
                admin_id = created["admin_id"]

        session_cookie = create_admin_session_cookie_value(admin_id, clinic_id, email)
        redirect = RedirectResponse(url="/admin", status_code=status.HTTP_303_SEE_OTHER)
        redirect.set_cookie(COOKIE_NAME, session_cookie, max_age=SESSION_MAX_AGE, httponly=True, samesite="lax", secure=settings.COOKIE_SECURE)
        return redirect
    except Exception as e:
        return templates.TemplateResponse("signup.html", {"request": request, "error": f"Registration failed: {str(e)}"})

@app.get("/login", response_class=HTMLResponse)
async def login_get(request: Request):
    return templates.TemplateResponse("login.html", {"request": request, "error": None})

@app.post("/login", response_class=HTMLResponse)
async def login_post(
    request: Request,
    response: Response,
    email: str = Form(...),
    password: str = Form(...)
):
    email = email.strip().lower()
    check_login_rate_limit(email)

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, clinic_id, email, password_hash, role FROM admin_by_email(%s);", (email,))
            user = cur.fetchone()

    if not user or not verify_password(user[3], password):
        record_failed_login(email)
        return templates.TemplateResponse("login.html", {"request": request, "error": "Invalid email or password."})

    clear_login_attempts(email)
    admin_id, clinic_id, user_email = user[0], user[1], user[2]
    role = user[4] if len(user) > 4 and user[4] else "owner"
    session_cookie = create_admin_session_cookie_value(admin_id, clinic_id, user_email, role)
    redirect = RedirectResponse(url="/admin", status_code=status.HTTP_303_SEE_OTHER)
    redirect.set_cookie(COOKIE_NAME, session_cookie, max_age=SESSION_MAX_AGE, httponly=True, samesite="lax", secure=settings.COOKIE_SECURE)
    return redirect

@app.get("/logout")
async def logout():
    redirect = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    redirect.delete_cookie(COOKIE_NAME, httponly=True, samesite="lax", secure=settings.COOKIE_SECURE)
    return redirect

# ----------------- Helper: Fetch Clinic Info -----------------

def _get_admin_clinic(admin: dict) -> dict:
    clinic_id = admin["clinic_id"]
    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, slug, contact_email, webhook_url, webhook_secret FROM clinics WHERE id = %s;", (clinic_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Clinic not found")
            return {
                "id": str(row[0]),
                "name": row[1],
                "slug": row[2],
                "contact_email": row[3],
                "webhook_url": row[4],
                "webhook_secret": row[5],
                "role": admin.get("role", "owner")
            }

# ----------------- Admin Dashboard -----------------

@app.get("/admin", response_class=HTMLResponse)
async def dashboard(request: Request, admin: dict = Depends(require_admin)):
    clinic = _get_admin_clinic(admin)
    clinic_id = clinic["id"]

    analytics_data = get_analytics(clinic_id)
    summary = analytics_data["summary"]

    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM knowledge_items WHERE clinic_id = %s;", (clinic_id,))
            total_knowledge = cur.fetchone()[0]

            cur.execute("SELECT COUNT(*) FROM api_keys WHERE clinic_id = %s AND revoked_at IS NULL;", (clinic_id,))
            total_keys = cur.fetchone()[0]

    stats = {
        "total_questions": summary["total_questions"],
        "total_pending": summary["total_pending"],
        "total_good": summary["total_good"],
        "total_bad": summary["total_bad"],
        "total_lessons": summary["total_lessons"],
        "total_lessons_used": summary["total_lessons_used"],
        "total_knowledge": total_knowledge,
        "total_keys": total_keys
    }

    pending_items = get_pending_questions(clinic_id, status_filter="pending")[:4]

    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "clinic": clinic,
        "stats": stats,
        "pending_items": pending_items,
        "active_page": "dashboard"
    })

# ----------------- Knowledge Base -----------------

@app.get("/admin/knowledge", response_class=HTMLResponse)
async def knowledge_list(request: Request, admin: dict = Depends(require_admin)):
    clinic = _get_admin_clinic(admin)
    clinic_id = clinic["id"]

    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, type, title, body, status, error_message, updated_at, is_locked
                FROM knowledge_items
                WHERE clinic_id = %s
                ORDER BY created_at DESC;
            """, (clinic_id,))
            rows = cur.fetchall()
            items = [
                {
                    "id": str(r[0]),
                    "type": r[1],
                    "title": r[2],
                    "body": r[3],
                    "status": r[4],
                    "error_message": r[5],
                    "updated_at": r[6].strftime("%Y-%m-%d %H:%M") if r[6] else "",
                    "is_locked": bool(r[7])
                }
                for r in rows
            ]

    return templates.TemplateResponse("knowledge.html", {
        "request": request,
        "clinic": clinic,
        "items": items,
        "active_page": "knowledge"
    })

@app.post("/admin/knowledge/text")
async def add_text_knowledge(
    title: str = Form(...),
    body: str = Form(...),
    is_locked: str = Form(""),
    admin: dict = Depends(require_admin)
):
    clinic_id = admin["clinic_id"]
    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO knowledge_items (clinic_id, type, title, body, status, is_locked)
                VALUES (%s, 'text', %s, %s, 'processing', %s)
                RETURNING id;
            """, (clinic_id, title.strip(), body.strip(), is_locked == "on"))
            item_id = cur.fetchone()[0]

    enqueue_job(clinic_id, "process_item", {"item_id": str(item_id)})
    return RedirectResponse(url="/admin/knowledge", status_code=status.HTTP_303_SEE_OTHER)

@app.post("/admin/knowledge/upload")
async def upload_document_knowledge(
    type: str = Form(...),
    title: str = Form(...),
    file: UploadFile = File(...),
    admin: dict = Depends(require_admin)
):
    clinic_id = admin["clinic_id"]
    contents = await file.read()
    
    # Check 10 MB limit
    if len(contents) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File exceeds 10 MB limit.")

    extracted_body = ""
    status_str = "processing"
    error_msg = None

    if type == "pdf":
        try:
            extracted_body = extract_text_from_pdf(contents)
        except ValueError as ve:
            # Scanned PDF without extractable text
            status_str = "failed"
            error_msg = str(ve)
    else:
        # Price list / CSV / plain text
        extracted_body = contents.decode("utf-8", errors="replace")

    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO knowledge_items (clinic_id, type, title, body, file_name, status, error_message)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id;
            """, (clinic_id, type, title.strip(), extracted_body, file.filename, status_str, error_msg))
            item_id = cur.fetchone()[0]

    if status_str != "failed":
        enqueue_job(clinic_id, "process_item", {"item_id": str(item_id)})

    return RedirectResponse(url="/admin/knowledge", status_code=status.HTTP_303_SEE_OTHER)

@app.post("/admin/knowledge/{id}/edit")
async def edit_knowledge(
    id: str,
    title: str = Form(...),
    body: str = Form(...),
    is_locked: str = Form(""),
    admin: dict = Depends(require_admin)
):
    clinic_id = admin["clinic_id"]
    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT type, title, body, file_name, is_locked FROM knowledge_items WHERE id = %s AND clinic_id = %s;",
                (id, clinic_id),
            )
            existing = cur.fetchone()
            if not existing:
                raise HTTPException(status_code=404, detail="Knowledge item not found")
            before_locked = bool(existing[4] if len(existing) > 4 else existing[0])
            if (admin.get("role") or "owner") != "owner" and before_locked:
                raise HTTPException(status_code=403, detail="Receptionists cannot edit locked answers.")

            before_state = {
                "type": existing[0] if len(existing) > 4 else "text",
                "title": existing[1] if len(existing) > 4 else None,
                "body": existing[2] if len(existing) > 4 else None,
                "file_name": existing[3] if len(existing) > 4 else None,
                "is_locked": before_locked,
            }
            after_state = {
                "type": before_state["type"],
                "title": title.strip(),
                "body": body.strip(),
                "file_name": before_state["file_name"],
                "is_locked": is_locked == "on",
            }

            cur.execute("""
                UPDATE knowledge_items
                SET title = %s, body = %s, status = 'processing', error_message = NULL, updated_at = now(),
                    is_locked = %s
                WHERE id = %s AND clinic_id = %s
                RETURNING id;
            """, (title.strip(), body.strip(), is_locked == "on", id, clinic_id))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Knowledge item not found")

            record_change(
                conn, clinic_id, "knowledge", id, "edit",
                before_state, after_state,
                admin.get("email") or admin.get("name"),
            )

    enqueue_job(clinic_id, "process_item", {"item_id": id})
    return RedirectResponse(url="/admin/knowledge", status_code=status.HTTP_303_SEE_OTHER)

@app.post("/admin/knowledge/{id}/delete")
async def delete_knowledge(id: str, admin: dict = Depends(require_admin)):
    clinic_id = admin["clinic_id"]
    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT type, title, body, file_name, is_locked
                FROM knowledge_items
                WHERE id = %s AND clinic_id = %s;
            """, (id, clinic_id))
            existing = cur.fetchone()
            if not existing:
                raise HTTPException(status_code=404, detail="Knowledge item not found")

            cur.execute("DELETE FROM knowledge_items WHERE id = %s AND clinic_id = %s RETURNING id;", (id, clinic_id))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Knowledge item not found")

            record_change(
                conn, clinic_id, "knowledge", id, "delete",
                {
                    "type": existing[0],
                    "title": existing[1],
                    "body": existing[2],
                    "file_name": existing[3],
                    "is_locked": bool(existing[4]),
                },
                None,
                admin.get("email") or admin.get("name"),
            )
    return RedirectResponse(url="/admin/knowledge", status_code=status.HTTP_303_SEE_OTHER)

# ----------------- Pending Questions -----------------

@app.get("/admin/pending", response_class=HTMLResponse)
async def pending_page(request: Request, status: str = "pending", admin: dict = Depends(require_admin)):
    clinic = _get_admin_clinic(admin)
    clinic_id = clinic["id"]
    questions = get_pending_questions(clinic_id, status_filter=status)
    return templates.TemplateResponse("pending.html", {
        "request": request,
        "clinic": clinic,
        "questions": questions,
        "status_filter": status,
        "active_page": "pending"
    })


@app.get("/admin/pending.csv")
async def pending_csv(status: str = "pending", admin: dict = Depends(require_admin)):
    questions = get_pending_questions(admin["clinic_id"], status_filter=status)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Question", "Patient", "Email", "Status", "Asked At", "Repeat Count"])
    for question in questions:
        writer.writerow([
            question["text"], question["patient_name"], question["patient_email"],
            question["status"], question["asked_at"], question["times_asked"],
        ])
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="pending.csv"'},
    )


@app.get("/admin/settings", response_class=HTMLResponse)
async def clinic_settings_page(request: Request, saved: str = "", error: str = "", admin: dict = Depends(require_owner)):
    clinic = _get_admin_clinic(admin)
    clinic_id = clinic["id"]
    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT phone, emergency_number, opening_time, closing_time, confidence_limit FROM clinics WHERE id = %s;",
                (clinic_id,),
            )
            row = cur.fetchone()
            phone, emergency_number, opening_time, closing_time = row[:4]
            confidence_limit = row[4] if len(row) > 4 else 70
    embed_script = (
        f'<script src="{settings.APP_BASE_URL.rstrip("/")}/embed.js" '
        f'data-clinic="{clinic["slug"]}" async></script>'
    )
    return templates.TemplateResponse("settings.html", {
        "request": request,
        "clinic": clinic,
        "phone": phone,
        "emergency_number": emergency_number,
        "opening_time": opening_time.strftime("%H:%M") if opening_time else "",
        "closing_time": closing_time.strftime("%H:%M") if closing_time else "",
        "confidence_limit": confidence_limit,
        "embed_script": embed_script,
        "saved": saved == "1",
        "error": error,
        "active_page": "settings",
    })


@app.post("/admin/settings")
async def save_clinic_settings(
    phone: str = Form(""),
    emergency_number: str = Form(""),
    opening_time: str = Form(""),
    closing_time: str = Form(""),
    confidence_limit: Optional[str] = Form(None),
    admin: dict = Depends(require_owner),
):
    clinic = _get_admin_clinic(admin)
    clinic_id = clinic["id"]
    phone = phone.strip() or None
    emergency_number = emergency_number.strip() or None
    if phone and len(phone) > 30:
        raise HTTPException(status_code=400, detail="Phone number is too long.")
    if emergency_number and len(emergency_number) > 20:
        raise HTTPException(status_code=400, detail="Emergency number is too long.")

    parsed_opening = None
    parsed_closing = None
    if opening_time:
        try:
            parsed_opening = datetime.strptime(opening_time, "%H:%M").time()
        except ValueError:
            raise HTTPException(status_code=400, detail="Opening time must be in HH:MM format.")
    if closing_time:
        try:
            parsed_closing = datetime.strptime(closing_time, "%H:%M").time()
        except ValueError:
            raise HTTPException(status_code=400, detail="Closing time must be in HH:MM format.")

    parsed_confidence = None
    if isinstance(confidence_limit, str) and confidence_limit.strip() != "":
        try:
            parsed_confidence = int(confidence_limit)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Confidence limit must be a whole number.")
        if not 0 <= parsed_confidence <= 100:
            raise HTTPException(status_code=400, detail="Confidence limit must be between 0 and 100.")

    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE clinics SET phone = %s, emergency_number = %s, opening_time = %s, closing_time = %s WHERE id = %s;",
                (phone, emergency_number, parsed_opening, parsed_closing, clinic_id),
            )
            if parsed_confidence is not None:
                cur.execute(
                    "UPDATE clinics SET confidence_limit = %s WHERE id = %s;",
                    (parsed_confidence, clinic_id),
                )
    return RedirectResponse(url="/admin/settings?saved=1", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/admin/receptionists")
async def add_receptionist(
    email: str = Form(...),
    password: str = Form(...),
    admin: dict = Depends(require_owner),
):
    clinic_id = admin["clinic_id"]
    email = email.strip().lower()
    if not is_valid_email(email):
        return RedirectResponse(url="/admin/settings?error=email", status_code=status.HTTP_303_SEE_OTHER)
    if len(password) < 8:
        return RedirectResponse(url="/admin/settings?error=password", status_code=status.HTTP_303_SEE_OTHER)

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_email_exists(%s);", (email,))
            if cur.fetchone()[0]:
                return RedirectResponse(url="/admin/settings?error=exists", status_code=status.HTTP_303_SEE_OTHER)
            cur.execute(
                "SELECT create_receptionist(%s, %s, %s);",
                (clinic_id, email, hash_password(password)),
            )

    return RedirectResponse(url="/admin/settings?saved=1", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/admin/pending/{id}/reply")
async def reply_pending(
    id: str,
    reply_text: str = Form(...),
    save_as_faq: str = Form(""),
    admin: dict = Depends(require_admin),
):
    clinic_id = admin["clinic_id"]
    reply_to_pending_question(clinic_id, id, reply_text)
    if save_as_faq == "on":
        add_reply_to_knowledge(clinic_id, id)
    return RedirectResponse(url="/admin/pending?status=resolved", status_code=status.HTTP_303_SEE_OTHER)

@app.post("/admin/pending/{id}/to-knowledge")
async def add_pending_to_knowledge(id: str, admin: dict = Depends(require_admin)):
    clinic_id = admin["clinic_id"]
    add_reply_to_knowledge(clinic_id, id)
    return RedirectResponse(url="/admin/knowledge", status_code=status.HTTP_303_SEE_OTHER)

# ----------------- Appointments -----------------

@app.get("/admin/appointments", response_class=HTMLResponse)
async def appointments_page(request: Request, admin: dict = Depends(require_admin)):
    clinic = _get_admin_clinic(admin)
    clinic_id = clinic["id"]
    appointments = list_appointments(clinic_id)
    return templates.TemplateResponse("appointments.html", {
        "request": request,
        "clinic": clinic,
        "appointments": appointments,
        "active_page": "appointments"
    })


@app.post("/admin/appointments/{id}/confirm")
async def confirm_appointment_endpoint(id: str, admin: dict = Depends(require_admin)):
    clinic_id = admin["clinic_id"]
    try:
        confirm_appointment(clinic_id, id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Appointment not found")
    return RedirectResponse(url="/admin/appointments", status_code=status.HTTP_303_SEE_OTHER)


# ----------------- Answers & Ratings -----------------

@app.get("/admin/answers", response_class=HTMLResponse)
async def answers_page(request: Request, admin: dict = Depends(require_admin)):
    clinic = _get_admin_clinic(admin)
    clinic_id = clinic["id"]

    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT a.id, a.text, a.kind, a.source_title, a.created_at, q.text,
                       rt.admin_rating, rt.patient_good, rt.patient_bad, a.confidence
                FROM answers a
                JOIN questions q ON a.question_id = q.id
                LEFT JOIN LATERAL (
                    SELECT
                        max(r.value) FILTER (WHERE r.session_id IS NULL) AS admin_rating,
                        count(*) FILTER (WHERE r.session_id IS NOT NULL AND r.value = 'good') AS patient_good,
                        count(*) FILTER (WHERE r.session_id IS NOT NULL AND r.value = 'bad') AS patient_bad
                    FROM ratings r
                    WHERE r.clinic_id = a.clinic_id AND r.answer_id = a.id
                ) rt ON true
                WHERE a.clinic_id = %s
                ORDER BY a.created_at DESC
                LIMIT 30;
            """, (clinic_id,))
            rows = cur.fetchall()
            answers = [
                {
                    "id": str(r[0]),
                    "text": r[1],
                    "kind": r[2],
                    "source_title": r[3],
                    "created_at": r[4].strftime("%Y-%m-%d %H:%M") if r[4] else "",
                    "question_text": mask_contacts(r[5]),
                    "rating": r[6],
                    "patient_good": r[7],
                    "patient_bad": r[8],
                    "confidence_pct": round(float(r[9]) * 100) if r[9] is not None else None
                }
                for r in rows
            ]

    return templates.TemplateResponse("answers.html", {
        "request": request,
        "clinic": clinic,
        "answers": answers,
        "side_by_side": None,
        "active_page": "answers"
    })

@app.post("/admin/answers/{id}/rating")
async def submit_rating(
    id: str,
    value: str = Form(...),
    correct_answer: Optional[str] = Form(None),
    comment: Optional[str] = Form(None),
    reason: Optional[str] = Form(None),
    admin: dict = Depends(require_admin)
):
    clinic_id = admin["clinic_id"]
    rate_answer(clinic_id, id, value, correct_answer=correct_answer, comment=comment, reason=reason)
    return RedirectResponse(url="/admin/answers", status_code=status.HTTP_303_SEE_OTHER)

@app.post("/admin/answers/{id}/ask-again", response_class=HTMLResponse)
async def ask_again_endpoint(request: Request, id: str, admin: dict = Depends(require_admin)):
    clinic = _get_admin_clinic(admin)
    clinic_id = clinic["id"]
    result = ask_again(clinic_id, id)

    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT a.id, a.text, a.kind, a.source_title, a.created_at, q.text,
                       rt.admin_rating, rt.patient_good, rt.patient_bad, a.confidence
                FROM answers a
                JOIN questions q ON a.question_id = q.id
                LEFT JOIN LATERAL (
                    SELECT
                        max(r.value) FILTER (WHERE r.session_id IS NULL) AS admin_rating,
                        count(*) FILTER (WHERE r.session_id IS NOT NULL AND r.value = 'good') AS patient_good,
                        count(*) FILTER (WHERE r.session_id IS NOT NULL AND r.value = 'bad') AS patient_bad
                    FROM ratings r
                    WHERE r.clinic_id = a.clinic_id AND r.answer_id = a.id
                ) rt ON true
                WHERE a.clinic_id = %s
                ORDER BY a.created_at DESC
                LIMIT 30;
            """, (clinic_id,))
            rows = cur.fetchall()
            answers = [
                {
                    "id": str(r[0]),
                    "text": r[1],
                    "kind": r[2],
                    "source_title": r[3],
                    "created_at": r[4].strftime("%Y-%m-%d %H:%M") if r[4] else "",
                    "question_text": mask_contacts(r[5]),
                    "rating": r[6],
                    "patient_good": r[7],
                    "patient_bad": r[8],
                    "confidence_pct": round(float(r[9]) * 100) if r[9] is not None else None
                }
                for r in rows
            ]

    return templates.TemplateResponse("answers.html", {
        "request": request,
        "clinic": clinic,
        "answers": answers,
        "side_by_side": result,
        "active_page": "answers"
    })

# ----------------- Lessons Management -----------------

@app.get("/admin/lessons", response_class=HTMLResponse)
async def lessons_page(request: Request, admin: dict = Depends(require_admin)):
    clinic = _get_admin_clinic(admin)
    clinic_id = clinic["id"]
    lessons = list_lessons(clinic_id)
    return templates.TemplateResponse("lessons.html", {
        "request": request,
        "clinic": clinic,
        "lessons": lessons,
        "active_page": "lessons"
    })

@app.post("/admin/lessons/{id}/toggle")
async def toggle_lesson_post(id: str, enabled: str = Form(...), admin: dict = Depends(require_admin)):
    clinic_id = admin["clinic_id"]
    is_enabled = enabled.lower() == "true"
    toggle_lesson(clinic_id, id, is_enabled)
    return RedirectResponse(url="/admin/lessons", status_code=status.HTTP_303_SEE_OTHER)

@app.patch("/admin/lessons/{id}")
async def toggle_lesson_patch(id: str, request: Request, admin: dict = Depends(require_admin)):
    clinic_id = admin["clinic_id"]
    body = await request.json()
    enabled = body.get("enabled", True)
    success = toggle_lesson(clinic_id, id, enabled)
    if not success:
        raise HTTPException(status_code=404, detail="Lesson not found")
    return {"success": True, "enabled": enabled}

@app.post("/admin/lessons/{id}/delete")
async def delete_lesson_post(id: str, admin: dict = Depends(require_admin)):
    clinic_id = admin["clinic_id"]
    delete_lesson(clinic_id, id)
    return RedirectResponse(url="/admin/lessons", status_code=status.HTTP_303_SEE_OTHER)

@app.delete("/admin/lessons/{id}")
async def delete_lesson_delete(id: str, admin: dict = Depends(require_admin)):
    clinic_id = admin["clinic_id"]
    success = delete_lesson(clinic_id, id)
    if not success:
        raise HTTPException(status_code=404, detail="Lesson not found")
    return {"success": True}

# ----------------- Analytics -----------------

@app.get("/admin/analytics", response_class=HTMLResponse)
async def analytics_page(request: Request, admin: dict = Depends(require_admin)):
    clinic = _get_admin_clinic(admin)
    clinic_id = clinic["id"]
    data = get_analytics(clinic_id)
    return templates.TemplateResponse("analytics.html", {
        "request": request,
        "clinic": clinic,
        "analytics": data,
        "active_page": "analytics"
    })


@app.post("/admin/analytics/send-weekly")
async def send_weekly_now(admin: dict = Depends(require_admin)):
    """Send this clinic's weekly summary email now (same content as the Monday cron)."""
    sent = send_weekly_summary(admin["clinic_id"])
    result = "sent" if sent else "failed"
    return RedirectResponse(url=f"/admin/analytics?weekly={result}", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/admin/analytics.csv")
async def analytics_csv(admin: dict = Depends(require_admin)):
    data = get_analytics(admin["clinic_id"])
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Section", "Label", "Value"])
    for key, value in data["summary"].items():
        writer.writerow(["Summary", key, value])
    for item in data["top_unanswered"]:
        writer.writerow(["Top unanswered", item["question"], item["count"]])
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="analytics.csv"'},
    )


# ----------------- Change History -----------------

@app.get("/admin/history", response_class=HTMLResponse)
async def history_page(request: Request, admin: dict = Depends(require_admin)):
    clinic = _get_admin_clinic(admin)
    clinic_id = clinic["id"]
    changes = list_changes(clinic_id)
    return templates.TemplateResponse("history.html", {
        "request": request,
        "clinic": clinic,
        "changes": changes,
        "active_page": "history"
    })


@app.post("/admin/history/{id}/undo")
async def undo_history(id: str, admin: dict = Depends(require_admin)):
    clinic_id = admin["clinic_id"]
    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT k.is_locked
                FROM change_history h
                JOIN knowledge_items k
                  ON k.id = h.entity_id AND k.clinic_id = h.clinic_id
                WHERE h.id = %s AND h.clinic_id = %s AND h.entity_type = 'knowledge';
            """, (id, clinic_id))
            locked_item = cur.fetchone()
            if locked_item and (admin.get("role") or "owner") != "owner" and locked_item[0]:
                raise HTTPException(
                    status_code=403,
                    detail="Receptionists cannot undo changes to locked answers.",
                )
    try:
        undo_change(clinic_id, id, admin.get("email") or admin.get("name"))
    except ValueError:
        raise HTTPException(status_code=404, detail="Change not found or cannot be undone")
    return RedirectResponse(url="/admin/history", status_code=status.HTTP_303_SEE_OTHER)


# ----------------- API Keys & Webhooks -----------------

@app.get("/admin/api", response_class=HTMLResponse)
async def api_page(request: Request, admin: dict = Depends(require_owner)):
    clinic = _get_admin_clinic(admin)
    clinic_id = clinic["id"]

    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, name, key_prefix, rate_limit_per_min, created_at, last_used_at
                FROM api_keys
                WHERE clinic_id = %s AND revoked_at IS NULL
                ORDER BY created_at DESC;
            """, (clinic_id,))
            rows = cur.fetchall()
            keys = [
                {
                    "id": str(r[0]),
                    "name": r[1],
                    "key_prefix": r[2],
                    "rate_limit_per_min": r[3],
                    "created_at": r[4].strftime("%Y-%m-%d %H:%M") if r[4] else "",
                    "last_used_at": r[5].strftime("%Y-%m-%d %H:%M") if r[5] else None
                }
                for r in rows
            ]

    new_key = request.scope.get("session", {}).pop("newly_created_key", None)

    return templates.TemplateResponse("api.html", {
        "request": request,
        "clinic": clinic,
        "keys": keys,
        "newly_created_key": new_key,
        "active_page": "api"
    })

@app.post("/admin/api/keys")
async def create_api_key_endpoint(
    request: Request,
    name: str = Form(...),
    admin: dict = Depends(require_owner)
):
    clinic_id = admin["clinic_id"]
    raw_key, prefix = generate_clinic_api_key(clinic_id, name.strip())

    clinic = _get_admin_clinic(admin)
    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, key_prefix, rate_limit_per_min, created_at, last_used_at FROM api_keys WHERE clinic_id = %s AND revoked_at IS NULL ORDER BY created_at DESC;", (clinic_id,))
            rows = cur.fetchall()
            keys = [{"id": str(r[0]), "name": r[1], "key_prefix": r[2], "rate_limit_per_min": r[3], "created_at": r[4].strftime("%Y-%m-%d %H:%M"), "last_used_at": r[5]} for r in rows]

    return templates.TemplateResponse("api.html", {
        "request": request,
        "clinic": clinic,
        "keys": keys,
        "newly_created_key": raw_key,
        "active_page": "api"
    })

@app.post("/admin/api/keys/{id}/delete")
async def revoke_api_key_endpoint(id: str, admin: dict = Depends(require_owner)):
    clinic_id = admin["clinic_id"]
    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE api_keys SET revoked_at = now() WHERE id = %s AND clinic_id = %s RETURNING id;", (id, clinic_id))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="API key not found")
    return RedirectResponse(url="/admin/api", status_code=status.HTTP_303_SEE_OTHER)

@app.delete("/admin/api-keys/{id}")
async def revoke_api_key_delete(id: str, admin: dict = Depends(require_owner)):
    clinic_id = admin["clinic_id"]
    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE api_keys SET revoked_at = now() WHERE id = %s AND clinic_id = %s RETURNING id;", (id, clinic_id))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="API key not found")
    return {"success": True}

@app.post("/admin/api/webhook")
async def update_webhook(
    webhook_url: Optional[str] = Form(None),
    webhook_secret: Optional[str] = Form(None),
    admin: dict = Depends(require_owner)
):
    clinic_id = admin["clinic_id"]
    if webhook_url and is_private_or_local_url(webhook_url):
        raise HTTPException(status_code=400, detail="Local and private network webhook URLs are disallowed.")

    with tenant_tx(clinic_id) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE clinics 
                SET webhook_url = %s, webhook_secret = %s 
                WHERE id = %s;
            """, (webhook_url.strip() if webhook_url else None, webhook_secret.strip() if webhook_secret else None, clinic_id))

    return RedirectResponse(url="/admin/api", status_code=status.HTTP_303_SEE_OTHER)

# ----------------- Public Patient Chat -----------------

@app.get("/c/{slug}", response_class=HTMLResponse)
async def patient_start_page(request: Request, slug: str):
    clinic = resolve_clinic_by_slug(slug)
    return templates.TemplateResponse("patient_start.html", {
        "request": request,
        "clinic": clinic
    })

@app.get("/c/{slug}/chat", response_class=HTMLResponse)
async def patient_chat_page(request: Request, slug: str):
    clinic, session = resolve_patient_session(request, slug)
    return templates.TemplateResponse("patient_chat.html", {
        "request": request,
        "clinic": clinic,
        "patient": session
    })
