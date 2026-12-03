# Clinic FAQ Bot - Architecture Blueprint

> **Project:** Multi-tenant AI patient FAQ platform for clinics
> **Domain:** Healthcare operations and patient communication
> **Approach:** Retrieval-augmented answers over clinic knowledge, strict grounding, row-level tenant isolation, and staff escalation through a Pending queue

---

## 1. System Overview

The runtime path is **linear**: a patient or API client sends a question, the answer pipeline applies safety checks in a fixed order, and the reply is either grounded clinic text or a Pending escalation. **Ingestion** is separate: uploads are chunked and embedded by a background worker. **Email and webhooks** also run through that worker.

```mermaid
flowchart TB
    subgraph UI[Interfaces]
        A1[Patient chat page]
        A2[Embed widget]
        A3[Admin dashboard]
        A4[Public REST API]
    end
    subgraph PIPE[Answer pipeline]
        B1[Session and safety checks]
        B2[Classify and retrieve]
        B3[Generate and ground]
        B4[Confidence and Pending]
    end
    subgraph DATA[Storage]
        C1[(PostgreSQL with pgvector and RLS)]
    end
    subgraph JOBS[Background jobs]
        D1[Job worker]
        D2[Email and webhook]
        D3[Chunk and embed]
    end
    A1 --> B1
    A2 --> B1
    A4 --> B1
    A3 --> C1
    B1 --> B2 --> B3 --> B4
    B4 --> C1
    C1 --> D1
    D1 --> D2
    D1 --> D3
    D3 --> C1
```

The chat page and embed widget share the same handlers. The public API uses a Bearer API key. The admin dashboard uses a signed cookie and never trusts a clinic ID from form fields.

---

## 2. Technology Stack

| Layer | Technology | Purpose |
|---|---|---|
| **Language** | Python 3.11 | Core runtime |
| **Web framework** | FastAPI | Typed routes, validation, OpenAPI docs |
| **Templates** | Jinja2 with HTMX | Server-rendered admin and chat pages |
| **Database** | PostgreSQL 16 with `pgvector` | Tenant data, vector search, full-text search |
| **DB access** | `psycopg` 3 with connection pool | Transactions and tenant-scoped SQL |
| **Isolation** | PostgreSQL Row-Level Security | Enforces `clinic_id` filtering in the database |
| **Passwords** | `argon2-cffi` | Admin and receptionist password hashing |
| **Chat LLM** | Gemini or NVIDIA OpenAI-compatible endpoint | Classification, generation, grounding check |
| **Embeddings** | Gemini `text-embedding-004`, 768 dimensions | Knowledge and lesson vectors |
| **PDF text** | `pypdf` | Extract text from uploaded PDFs |
| **Email** | Resend, Brevo or SMTP | Staff and patient notifications |
| **Signing** | `itsdangerous` | Signed admin session cookie |
| **Configuration** | `python-dotenv` and pydantic | `.env` loading and typed settings |

---

## 3. Database Schema

All tenant tables carry `clinic_id`. Row-Level Security is enabled and forced on the flow tables. Columns below come from the migration files.

```mermaid
erDiagram
    CLINICS ||--o{ ADMIN_USERS : has
    CLINICS ||--o{ KNOWLEDGE_ITEMS : owns
    KNOWLEDGE_ITEMS ||--o{ KNOWLEDGE_CHUNKS : splits_into
    CLINICS ||--o{ PATIENT_SESSIONS : hosts
    PATIENT_SESSIONS ||--o{ QUESTIONS : asks
    QUESTIONS ||--o{ ANSWERS : receives
    QUESTIONS ||--o{ PENDING_REPLIES : escalates
    ANSWERS ||--o{ RATINGS : rated_by
    CLINICS ||--o{ LESSONS : keeps
    CLINICS ||--o{ APPOINTMENTS : receives
    CLINICS ||--o{ API_KEYS : issues
    CLINICS ||--o{ JOBS : queues
    CLINICS {
        string id PK
        string name
        string slug
        string phone
        string emergency_number
        string opening_time
        string closing_time
        string timezone
        int confidence_limit
    }
    ADMIN_USERS {
        string id PK
        string clinic_id FK
        string email
        string role
    }
    KNOWLEDGE_ITEMS {
        string id PK
        string clinic_id FK
        string type
        string title
        string status
        boolean is_locked
    }
    KNOWLEDGE_CHUNKS {
        string id PK
        string clinic_id FK
        string item_id FK
        string content
        string embedding
    }
    PATIENT_SESSIONS {
        string id PK
        string clinic_id FK
        string token_hash
        string expires_at
        string booking_state
    }
    QUESTIONS {
        string id PK
        string clinic_id FK
        string session_id FK
        string text
        string status
        boolean is_urgent
    }
    ANSWERS {
        string id PK
        string clinic_id FK
        string question_id FK
        string kind
        float confidence
    }
    PENDING_REPLIES {
        string id PK
        string clinic_id FK
        string question_id FK
        string reply_text
        string email_status
    }
    RATINGS {
        string id PK
        string clinic_id FK
        string answer_id FK
        string session_id
        string value
        string bad_reason
    }
    LESSONS {
        string id PK
        string clinic_id FK
        string question_text
        string correct_answer
        boolean enabled
    }
    APPOINTMENTS {
        string id PK
        string clinic_id FK
        string name
        string preferred_time
        string status
    }
    API_KEYS {
        string id PK
        string clinic_id FK
        string key_prefix
        string key_hash
        int rate_limit_per_min
    }
    JOBS {
        string id PK
        string clinic_id FK
        string type
        string status
        int attempts
    }
```

**Schema highlights**

- `knowledge_chunks.embedding` is `vector(768)` with an HNSW cosine index; `tsv` is a generated full-text column.
- `answers.kind` is one of `ai`, `lesson`, `manual`, `fallback`. `questions.status` is one of `answered`, `pending`, `resolved`.
- `ratings` has one admin rating per answer (`session_id IS NULL`) and one patient rating per answer per session.
- `jobs.type` is one of `process_item`, `embed_lesson`, `send_email`, `send_webhook`.

---

## 4. Patient Question Pipeline

`answer_question` in `app/rag.py` runs the ordered checks. The chat and API routes then apply the per-clinic confidence limit and insert the question and answer rows.

```mermaid
flowchart TD
    Q[Patient message] --> S[Session and clinic check]
    S --> AH[After-hours text prepared for fallback]
    AH --> U{Urgent symptom}
    U -->|yes| EM[Emergency message]
    U -->|no| L{Locked answer match}
    L -->|yes| LK[Return locked text]
    L -->|no| B{Budget available}
    B -->|no| FB[Fallback and Pending]
    B -->|yes| C{Classify intent}
    C -->|medical or abuse| FB
    C -->|smalltalk| SM[Fixed greeting]
    C -->|faq| LS{Lesson match}
    LS -->|yes| LN[Return verified lesson]
    LS -->|no| HS[Hybrid vector and full-text search]
    HS --> T{Similarity at least threshold}
    T -->|no| FB
    T -->|yes| G[Generate answer]
    G --> V{Number and PASS grounding}
    V -->|no| FB
    V -->|yes| CL{Confidence at least limit}
    CL -->|no| FB
    CL -->|yes| OUT[Reply with source line]
    EM --> PEND[Pending queue and clinic email]
    EM --> OUT
    LK --> OUT
    SM --> OUT
    LN --> OUT
    FB --> PEND
    PEND --> OUT
```

**Pipeline notes**

- Urgent check runs first and never calls the model. The clinic is emailed at most once per chat session.
- Locked knowledge items are returned word for word with `kind='manual'` and confidence `1.0`.
- The after-hours text is placed in the fallback result and is used only when the final result is a fallback.
- Lessons are searched before knowledge chunks; hybrid search fuses vector and full-text results with Reciprocal Rank Fusion.
- Grounding requires every number in the answer to appear in context and the check model to reply `PASS`; confidence is stored as a 0 to 1 real and checked as a rounded percentage.

---

## 5. Staff Reply Pipeline

1. Staff opens `/admin/pending`; questions are masked, urgent first, then oldest first.
2. Staff submits `/admin/pending/{id}/reply` with reply text and an optional `save_as_faq` checkbox.
3. `reply_to_pending_question` locks the row `FOR UPDATE`; an already resolved question is a no-op.
4. If the patient email is valid, `send_email` emails the reply and records `email_status`.
5. A `pending_replies` row is inserted and the question status becomes `resolved`.
6. A `send_webhook` job is queued with event `question.answered`.
7. If Save as FAQ is checked, a `knowledge_items` row of type `qa` is created and a `process_item` job chunks and embeds it.

---

## 6. Confidence Limit and Escalation

| Item | Detail |
|---|---|
| Default | `70` |
| Stored in | `clinics.confidence_limit`, integer 0 to 100 (`013_confidence_limit.sql`) |
| Fallback default | `app/confidence.py` uses `70` if the lookup fails or is null |
| Set by | Owner on the Settings page; receptionists cannot open Settings |
| Below the limit | `apply_confidence_limit` replaces the answer with `FALLBACK_MESSAGE`, sets `kind='fallback'`, clears the source, and the question goes to Pending |
| Urgent messages | Checked before everything else and never given a normal FAQ answer |

Confidence is shown as a rounded 0 to 100 percentage in the staff answer log.

---

## 7. Tenancy and Security

- **Tenant transaction:** `tenant_tx(clinic_id)` runs `SELECT set_config('app.clinic_id', %s, true)` so the setting is local to the transaction (`app/db.py`).
- **RLS:** policies compare `clinic_id` to `current_setting('app.clinic_id')`; setup is in `006_rls.sql`, `007_pre_tenant_rls.sql`, `015_appointments.sql` and `016_change_history.sql`.
- **Pre-tenant lookups:** SECURITY DEFINER functions resolve clinic by slug, admin by email, API key by hash, session by token hash, and create clinic, receptionist and job claims.
- **Admin cookie:** `itsdangerous` signs a cookie carrying `admin_id`, `clinic_id`, `email` and `role`; `SESSION_MAX_AGE` is 7 days.
- **Patient session:** a random token is stored only as a SHA-256 hash; the session must match the clinic slug in the URL.
- **API keys:** format `cfb_...`; only the SHA-256 hash and an 8-character prefix are stored.
- **Cross-tenant access:** mismatched clinic IDs return 404, not 403.
- **Webhooks:** URLs to local or private networks are blocked, and payloads are signed with HMAC-SHA256.

---

## 8. Project File Structure

| File | Role |
|---|---|
| `app/main.py` | FastAPI app, admin routes, health check, settings, lifespan |
| `app/config.py`, `app/db.py` | Typed settings, connection pool, `get_db`, tenant-scoped `tenant_tx` |
| `app/auth.py`, `app/tenancy.py` | Password and cookie handling, patient tokens, role guards, clinic resolution |
| `app/chat.py`, `app/embed.py` | Patient chat routes, embed script and iframe routes, suggestions, patient ratings |
| `app/api_v1.py` | Keyed public API for ask and questions, key generation, rate limits |
| `app/rag.py`, `app/search.py`, `app/embeddings.py` | Answer pipeline, hybrid and lesson search, embeddings |
| `app/knowledge.py` | PDF extraction, chunking, embedding storage |
| `app/confidence.py` | Clinic confidence lookup and limit enforcement |
| `app/pending.py` | Pending list, staff reply, email, Save as FAQ |
| `app/learning.py`, `app/appointments.py` | Admin ratings, lessons, analytics, booking flow |
| `app/jobs.py` | Job worker, retries, email and webhook execution, SSRF guard |
| `app/scheduled.py`, `app/emailer.py` | Digests, weekly summary, Resend, Brevo and SMTP delivery |
| `app/history.py`, `app/privacy.py` | Change history and undo, email and phone masking |
| `app/validation.py`, `app/prompts.py` | Email validation, system prompts and fallback text |
| `migrations/` | Numbered SQL migrations 001 to 016: core, knowledge, chat, learning, API and jobs, RLS, ratings, urgent checks, locked answers, after-hours, bad reasons, confidence, receptionists, appointments, change history |
| `config/urgent_terms.txt` | Urgent symptom phrases |
| `scripts/` | Migration runner, scheduled email CLI, demo seed, terminal ask CLI |
| `render.yaml`, `requirements.txt`, `pytest.ini` | Deployment, dependencies, test configuration |

---

## 9. Key Dependencies

| Package | Role |
|---|---|
| `fastapi`, `uvicorn[standard]`, `starlette<1.0` | Web application, ASGI server, pinned framework |
| `jinja2`, `python-multipart` | HTML templates, forms and file uploads |
| `psycopg[binary,pool]` | PostgreSQL driver and connection pool |
| `google-genai`, `httpx` | Gemini calls, NVIDIA endpoint and Brevo HTTP calls |
| `argon2-cffi`, `itsdangerous` | Password hashing and signed admin session cookie |
| `pypdf`, `resend`, `pydantic`, `python-dotenv` | PDF text, email provider, models and `.env` loading |
| `pytest` | Test suite |

---

## 10. Development Commands

| Task | Command |
|---|---|
| Install dependencies | `pip install -r requirements.txt` |
| Create local config | `cp .env.example .env` |
| Apply migrations | `python scripts/migrate.py` |
| Run locally | `python -m uvicorn app.main:app --reload --port 8000` |
| Run tests | `pytest` |
| Send morning digest now | `python scripts/run_scheduled.py morning` |
| Send weekly summary now | `python scripts/run_scheduled.py weekly` |
| Seed demo data | `python scripts/seed_demo.py` |
| Ask from terminal | `python scripts/ask_cli.py <clinic_slug> "<question>"` |

---

## 11. Environment Variables

**Required at startup:** `DATABASE_URL`, `SECRET_KEY`.

**Required for migrations:** `MIGRATION_DATABASE_URL`, `APP_USER_PASSWORD`.

**Demo seed only:** `DEMO_ADMIN_PASSWORD`, `DEMO_WEBHOOK_SECRET`.

**Optional:** `COOKIE_SECURE`, `GEMINI_API_KEY`, `NVIDIA_API_KEY`, `NVIDIA_BASE_URL`,
`ANSWER_MODEL`, `CHECK_MODEL`, `EMBED_MODEL`, `EMAIL_PROVIDER`, `RESEND_API_KEY`,
`BREVO_API_KEY`, `MAIL_FROM`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`,
`APP_BASE_URL`, `LESSON_THRESHOLD`, `KNOWLEDGE_THRESHOLD`, `DAILY_AI_BUDGET_PER_CLINIC`.

---

## 12. Cloud Deployment

| Component | Service |
|---|---|
| **Web app** | Render Web Service (`clinic-faq-bot`, Python), health check `/healthz` |
| **Database** | Render Managed PostgreSQL (`clinic-faq-db`); README also lists Neon or Supabase |
| **Migrations** | Render pre-deploy command `python scripts/migrate.py` |
| **Morning digest** | Render cron job `morning-digest`, `30 3 * * *` UTC |
| **Weekly summary** | Render cron job `weekly-summary`, `30 3 * * 1` UTC |
| **Email** | Brevo HTTPS API in production (`EMAIL_PROVIDER=brevo`) |
| **Chat model** | Gemini by default; NVIDIA endpoint when `NVIDIA_API_KEY` and `NVIDIA_BASE_URL` are set |

Render blocks outbound SMTP, which is why production uses Brevo over HTTPS. The code default for `EMAIL_PROVIDER` remains `resend`.

---

## 13. Recent Changes

The supplied `Change_Summary.docx` records work on a different codebase (HybdRAG: `graph_store.py`, `rag_engine.py`, `pcc_memory.py`, and related files). None of those changes exist in Clinic FAQ Bot, so they are not carried into this section. The rows below are recent Clinic FAQ Bot changes confirmed in git history and source.

| # | Area | Change | Evidence |
|---|---|---|---|
| 1 | Confidence | Per-clinic confidence limit added; answers below the limit go to Pending and confidence scores are shown | `migrations/013_confidence_limit.sql`, `app/confidence.py`, commit `f64ac09` |
| 2 | Ratings | Bad ratings require a reason: wrong, incomplete or unclear; analytics counts each reason | `migrations/012_bad_rating_reasons.sql`, `app/learning.py`, commit `b661135` |
| 3 | Access | Receptionist accounts added; only owners open Settings and API pages | `migrations/014_receptionist.sql`, `app/auth.py`, commit `f8471a5` |
| 4 | Appointments | Patients request appointments in chat; staff confirm and the patient is emailed | `migrations/015_appointments.sql`, `app/appointments.py`, commit `8f05b9a` |
| 5 | Audit | Knowledge and lesson edits, deletes and toggles are recorded in Change History with undo | `migrations/016_change_history.sql`, `app/history.py`, commit `a12ad2b` |
| 6 | Access | Receptionists cannot undo changes to locked answers; the undo button is hidden for them | `app/main.py`, `tests/test_history.py`, commits `d62c25a`, `d48fa0d` |
| 7 | Analytics | Send weekly summary now button emails the same summary as the Monday cron | `app/main.py`, `app/scheduled.py`, commit `6c29d2b` |
| 8 | Mobile | Mobile-first layout with 768 px and 1024 px breakpoints and scrollable tables | `app/static/styles.css`, commit `5466ca7` |
| 9 | Privacy | Pending CSV masks email addresses and reports the correct repeat count | `app/pending.py`, commit `12fbece` |
| 10 | Reliability | Worker retries failed jobs at 60 s, 300 s and 1800 s before marking them failed | `app/jobs.py`, `tests/test_worker_resilience.py`, `docs/fixes/INDEX.md` |
| 11 | Security | Admin cookies use `COOKIE_SECURE`; API keys and patient tokens are stored as SHA-256 hashes | `app/auth.py`, `tests/test_cookie_security.py`, `docs/fixes/INDEX.md` |

Verification: all ten commit hashes in this table resolve in git history. The receptionist undo restriction is confirmed by `d62c25a`, its test in `d48fa0d`, and `tests/test_history.py`. No section 13 item is unverified.

---

## 14. Known Gaps and Open Issues

| Issue | Status | Reason |
|---|---|---|
| API question masking | open | `POST /api/v1/ask` stores raw question text; only the chat and embed paths call `mask_contacts` |
| Unused emergency number | open | Settings stores `clinics.emergency_number`, but the emergency reply reads only `clinics.phone` |
| `answers.model` not populated | open | The column exists, but inserts in `app/chat.py`, `app/api_v1.py` and `app/learning.py` never write it |
| After-hours scope | open | After-hours text is used only on the fallback path; answered AI, lesson, smalltalk and locked replies bypass it |
