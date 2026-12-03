# Clinic FAQ Bot — Architecture

## 1. Overview

Clinic FAQ Bot is a multi-tenant SaaS that gives each clinic a grounded AI FAQ chatbot.
Patients ask questions in a hosted chat page or an embedded widget. Clinic staff (owners and
receptionists) answer escalated questions from an admin dashboard. External systems call a
keyed REST API. Everything is scoped to one clinic by `clinic_id`.

Stack: Python 3.11, FastAPI, Jinja2 templates + HTMX, PostgreSQL 16 with `pgvector`,
`psycopg` 3 connection pool, Argon2 password hashing, Gemini (`google-genai`) or an
OpenAI-compatible NVIDIA endpoint, and email through Resend, Brevo or SMTP.

---

## 2. Layered model

| Layer | Responsibility | Why this approach |
|---|---|---|
| Presentation | Admin dashboard, patient chat page, embed widget, public REST API | One backend serves all channels; server-rendered pages keep the app small. |
| Orchestration | `answer_question` runs urgent check, locked answers, budget, classification, lessons, retrieval, generation, grounding | A single ordered pipeline makes safety rules auditable. |
| Retrieval and grounding | pgvector cosine search + PostgreSQL full-text search fused with RRF; strict number/PASS grounding check | Hybrid search improves recall; grounding blocks invented facts. |
| Confidence and escalation | Per-clinic `confidence_limit` turns low-confidence answers into Pending questions | Clinics decide their own risk tolerance. |
| Data isolation | `tenant_tx` sets `app.clinic_id`; PostgreSQL RLS on tenant tables; SECURITY DEFINER lookups | The database enforces isolation even if application code forgets. |
| Ingestion | Text/PDF/price-list upload, chunking, embedding, stored in `knowledge_chunks` | Knowledge is normalized into searchable chunks. |
| Notifications | Threaded job worker, email (Resend/Brevo/SMTP), HMAC-signed webhooks, digests | Slow external calls stay out of request handlers. |
| Configuration | `app/config.py` pydantic `Settings`, `.env`, `render.yaml` | One typed place for defaults and deployment values. |

---

## 3. End-to-end flow

```mermaid
flowchart TB
  subgraph UI[Interfaces]
    A1[Patient chat page]
    A2[Embed widget]
    A3[Admin dashboard]
    A4[Public REST API]
  end
  subgraph PIPE[Answer pipeline]
    B1[Session check]
    B2[Urgent check]
    B3[Locked answer]
    B4[Booking flow]
    B5[Classify intent]
    B6[Lesson search]
    B7[Hybrid search]
    B8[Generate answer]
    B9[Grounding check]
    B10[Confidence limit]
    B11[Fallback and Pending]
  end
  subgraph DATA[Data store]
    C1[(PostgreSQL plus pgvector)]
    C2[RLS by clinic id]
  end
  subgraph JOBS[Background jobs]
    D1[Job worker]
    D2[Email]
    D3[Webhook]
    D4[Chunk and embed]
  end
  A1 --> B1
  A2 --> B1
  A4 --> B1
  B1 --> B2
  B2 --> B3
  B3 --> B4
  B4 --> B5
  B5 --> B6
  B6 --> B7
  B7 --> B8
  B8 --> B9
  B9 --> B10
  B10 --> B11
  B10 --> C1
  B11 --> C1
  A3 --> C1
  C1 --> C2
  C1 --> D1
  D1 --> D2
  D1 --> D3
  D1 --> D4
  D4 --> C1
```

---

## 4. Request lifecycle, patient question

1. Patient opens `/c/{slug}` or `/embed/{slug}` and creates a session with name and email.
   A random token is stored as a cookie; only its SHA-256 hash goes to `patient_sessions`.
2. Patient posts text to `/c/{slug}/messages` or `/embed/{slug}/messages`.
3. `resolve_patient_session` validates the cookie hash, expiry, and that the session clinic matches the URL slug.
4. Empty text returns 400.
5. If `is_booking_request` matches, or a booking draft exists, the booking flow runs and skips RAG.
6. In the chat and embed paths the question is masked with `mask_contacts` and passed to `answer_question`. The public API path does not mask question text (see Discrepancies).
7. Inside the pipeline: after-hours message is prepared; urgent symptom check runs first and returns an emergency message with no model call.
8. A matching locked knowledge item is returned word for word with `kind='manual'`.
9. Daily AI budget is checked; over budget falls back immediately.
10. Intent is classified as `faq`, `medical`, `smalltalk` or `abuse`. Medical and abuse fall back; smalltalk returns a fixed greeting.
11. Lessons are searched first (cosine similarity, `LESSON_THRESHOLD` default `0.85`).
12. Hybrid search runs over knowledge chunks (vector + full-text, RRF fusion).
13. If no chunk or best similarity is below `KNOWLEDGE_THRESHOLD` (default `0.55`), fall back.
14. The answer model generates an answer from the retrieved context only.
15. Grounding check requires every number in the answer to appear in context and the check model to reply `PASS`.
16. Any failure returns `FALLBACK_MESSAGE` and `kind='fallback'`.
17. Back in the route, `apply_confidence_limit` compares the 0–100 confidence to the clinic limit; below the limit becomes a fallback.
18. The question and answer rows are inserted; lesson usage is recorded when a lesson answered.
19. If urgent, the clinic is emailed at most once per chat session and `urgent_alerted_at` is set.
20. If fallback, the clinic contact email receives a Pending notification.
21. The response returns `question_id`, `answer_id`, text, kind and source; the UI shows the reply and a Source line (`Clinic team` when empty).

---

## 5. Request lifecycle, staff reply

1. Staff opens `/admin/pending` (any admin role); questions are masked, urgent first, then oldest first.
2. Staff submits `/admin/pending/{id}/reply` with reply text and optional `save_as_faq`.
3. `reply_to_pending_question` locks the question `FOR UPDATE`; an already resolved question is a no-op.
4. If the patient email is valid, `send_email` sends the reply directly and records `email_status`.
5. A `pending_replies` row is inserted and the question status becomes `resolved`.
6. A `send_webhook` job is queued with event `question.answered`.
7. If `save_as_faq` is on (or `/to-knowledge` is used), `add_reply_to_knowledge` creates a `knowledge_items` row of type `qa` linked by `source_question_id`.
8. A `process_item` job is queued to chunk and embed the new item.
9. The worker claims jobs with `claim_job()`, executes them, and retries failures at 60s, 300s, 1800s before marking them failed.

---

## 6. Confidence limit and escalation

- Each clinic has `clinics.confidence_limit`, an integer 0–100 with default `70` (`013_confidence_limit.sql`).
- `app/confidence.py` also defaults to `70` when the lookup fails or the value is null.
- Owners set it on the Settings page (`POST /admin/settings`); receptionists cannot open Settings.
- Confidence is stored as a 0–1 real and displayed as a rounded percentage.
- `apply_confidence_limit` replaces answers below the limit with `FALLBACK_MESSAGE`, sets `kind='fallback'` and clears the source. The question then goes to Pending.
- Urgent symptoms are checked before every other step and return an emergency message. Urgent messages never receive a normal FAQ answer.

---

## 7. Tenancy and data isolation

- Every tenant table carries `clinic_id`. See `006_rls.sql`, `007_pre_tenant_rls.sql`, `015_appointments.sql`, `016_change_history.sql`.
- `tenant_tx(clinic_id)` opens a transaction and runs `SELECT set_config('app.clinic_id', %s, true)` so the setting is transaction-local (`app/db.py`).
- RLS policies compare `clinic_id` to `current_setting('app.clinic_id')`; most tables also use `FORCE ROW LEVEL SECURITY`.
- Pre-tenant lookups use SECURITY DEFINER functions: `clinic_by_slug`, `admin_by_email`, `api_key_by_hash`, `session_by_token_hash`, `create_clinic`, `claim_job`, `create_receptionist`, `clinic_slug_exists`, `admin_email_exists`.
- Admin identity comes from the signed session cookie (`clinic_id`, role), never from form fields. API identity comes from a `cfb_` bearer key resolved by hash.
- A session or entity from another clinic is rejected; cross-tenant access returns 404, not 403.

---

## 8. Core files

| File | Role |
|---|---|
| `app/config.py` | Typed `Settings`, environment defaults, required variables. |
| `app/db.py` | Connection pool, `get_db`, tenant-scoped `tenant_tx`. |
| `app/auth.py` | Argon2 hashing, signed admin cookie, patient tokens, `require_admin`/`require_owner`. |
| `app/tenancy.py` | Slug, patient-session and API-key resolution with clinic checks. |
| `app/main.py` | FastAPI app, admin routes, dashboard pages, settings, health check. |
| `app/chat.py` | Patient chat routes, suggestions, message pipeline, patient ratings. |
| `app/embed.py` | `/embed.js` and iframe chat routes that reuse the chat handlers. |
| `app/api_v1.py` | Keyed public API: ask, questions, key generation, rate limiting. |
| `app/rag.py` | Core answer pipeline, urgent check, locked answers, grounding, language. |
| `app/search.py` | Lesson cosine search and hybrid RRF knowledge search. |
| `app/embeddings.py` | Gemini 768-dim embeddings with deterministic offline fallback. |
| `app/knowledge.py` | PDF extraction, text/price-list chunking, embedding storage. |
| `app/confidence.py` | Per-clinic confidence limit lookup and enforcement. |
| `app/pending.py` | Pending list, staff reply, email, save-as-FAQ. |
| `app/learning.py` | Admin ratings, lessons, analytics. |
| `app/appointments.py` | Booking conversation, appointment list and confirmation. |
| `app/jobs.py` | Job queue worker, email/webhook execution, SSRF guard. |
| `app/scheduled.py` | Morning Pending digest and weekly summary emails. |
| `app/emailer.py` | `send_email` for Resend, Brevo and SMTP. |
| `app/history.py` | Change history recording, listing and undo. |
| `app/privacy.py` | Email and phone masking. |
| `app/validation.py` | Email validation. |
| `app/prompts.py` | System prompts and fallback text. |
| `scripts/migrate.py` | Applies migrations, tracks `schema_migrations`, sets app user password. |
| `scripts/run_scheduled.py` | CLI for `morning` and `weekly` emails. |
| `scripts/seed_demo.py` | Local-only demo data and demo API key. |
| `scripts/ask_cli.py` | Command-line question through the RAG pipeline. |

---

## 9. Admin routes and API surface

### Admin pages and actions

| Area | Method and path | Purpose |
|---|---|---|
| Auth | `GET/POST /signup`, `GET/POST /login`, `GET /logout` | Clinic owner registration, login, logout. |
| Dashboard | `GET /admin` | Stats, recent pending items. |
| Knowledge | `GET /admin/knowledge` | List knowledge items. |
| Knowledge | `POST /admin/knowledge/text` | Add text or locked item. |
| Knowledge | `POST /admin/knowledge/upload` | Upload PDF, price list or text (10 MB limit). |
| Knowledge | `POST /admin/knowledge/{id}/edit` | Edit item, re-process, record history. |
| Knowledge | `POST /admin/knowledge/{id}/delete` | Delete item, record history. |
| Pending | `GET /admin/pending`, `GET /admin/pending.csv` | Pending list and masked CSV. |
| Pending | `POST /admin/pending/{id}/reply` | Email reply and optional save as FAQ. |
| Pending | `POST /admin/pending/{id}/to-knowledge` | Convert a reply into knowledge. |
| Settings | `GET/POST /admin/settings` | Phone, emergency number, hours, confidence limit, embed snippet (owner). |
| Settings | `POST /admin/receptionists` | Create a receptionist login (owner). |
| Appointments | `GET /admin/appointments`, `POST /admin/appointments/{id}/confirm` | List and confirm requests. |
| Answers | `GET /admin/answers`, `POST /admin/answers/{id}/rating`, `POST /admin/answers/{id}/ask-again` | Review, rate, rerun answers. |
| Lessons | `GET /admin/lessons`; `POST .../{id}/toggle`; `PATCH /admin/lessons/{id}`; `POST .../{id}/delete`; `DELETE /admin/lessons/{id}` | Manage verified lessons. |
| Analytics | `GET /admin/analytics`, `GET /admin/analytics.csv`, `POST /admin/analytics/send-weekly` | Charts, CSV, manual weekly email. |
| History | `GET /admin/history`, `POST /admin/history/{id}/undo` | Change log and undo. |
| API | `GET /admin/api`, `POST /admin/api/keys`, `POST /admin/api/keys/{id}/delete`, `DELETE /admin/api-keys/{id}`, `POST /admin/api/webhook` | API keys and webhook config (owner). |

### Public API

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/v1/ask` | Submit a question with a Bearer `cfb_` key; returns answer, status, source, question id. Stores the raw question text (not masked). |
| GET | `/api/v1/questions` | List clinic questions by status with cursor pagination. |

Health is `GET /healthz`; OpenAPI docs are at `/docs` and `/api/openapi.json`.

---

## 10. Data model

| Table | Key columns |
|---|---|
| `clinics` | `id`, `name`, `slug`, `contact_email`, `webhook_url`, `webhook_secret`, `phone`, `emergency_number`, `opening_time`, `closing_time`, `timezone`, `last_digest_sent_at`, `confidence_limit` |
| `admin_users` | `id`, `clinic_id`, `email`, `password_hash`, `role` (`owner`/`receptionist`) |
| `knowledge_items` | `id`, `clinic_id`, `type`, `title`, `body`, `file_name`, `status`, `error_message`, `source_question_id`, `is_locked` |
| `knowledge_chunks` | `id`, `clinic_id`, `item_id`, `chunk_index`, `content`, `tsv`, `embedding vector(768)`, `embedding_model` |
| `patient_sessions` | `id`, `clinic_id`, `name`, `email`, `token_hash`, `expires_at`, `booking_state` |
| `questions` | `id`, `clinic_id`, `session_id`, `patient_name`, `patient_email`, `source`, `text`, `status`, `asked_at`, `is_urgent`, `urgent_alerted_at` |
| `answers` | `id`, `clinic_id`, `question_id`, `text`, `kind`, `source_chunk_ids`, `source_title`, `lesson_id`, `confidence`, `model`, `tokens_in`, `tokens_out`, `replaces_answer_id` |
| `pending_replies` | `id`, `clinic_id`, `question_id`, `reply_text`, `emailed_at`, `email_status`, `added_to_knowledge_item_id` |
| `ratings` | `id`, `clinic_id`, `answer_id`, `session_id`, `value`, `correct_answer`, `comment`, `bad_reason` |
| `lessons` | `id`, `clinic_id`, `rating_id`, `question_text`, `bad_answer`, `correct_answer`, `comment`, `embedding`, `enabled`, `times_used` |
| `lesson_uses` | `id`, `clinic_id`, `lesson_id`, `answer_id`, `similarity`, `used_at` |
| `api_keys` | `id`, `clinic_id`, `name`, `key_prefix`, `key_hash`, `rate_limit_per_min`, `last_used_at`, `revoked_at` |
| `rate_limit_counters` | `api_key_id`, `window_start`, `count` |
| `webhook_deliveries` | `id`, `clinic_id`, `question_id`, `payload`, `attempt`, `status`, `response_code` |
| `jobs` | `id`, `clinic_id`, `type`, `payload`, `status`, `attempts`, `last_error`, `run_at` |
| `appointments` | `id`, `clinic_id`, `name`, `phone`, `preferred_time`, `status`, `patient_email`, `session_id` |
| `change_history` | `id`, `clinic_id`, `entity_type`, `entity_id`, `action`, `before_state`, `after_state`, `changed_by` |
| `audit_log` | `id`, `clinic_id`, `actor`, `action`, `target`, `at` |

---

## 11. Models and external services

| Step | Provider and value | Source |
|---|---|---|
| Answer generation | `ANSWER_MODEL`, default `gemini-3.5-flash-lite`; Gemini unless NVIDIA endpoint is configured | `app/config.py`, `app/rag.py` |
| Message classification | `CHECK_MODEL`, default `gemini-3.5-flash-lite` | `app/config.py`, `app/rag.py` |
| Grounding check | `CHECK_MODEL`, default `gemini-3.5-flash-lite` | `app/config.py`, `app/rag.py` |
| Embeddings | `EMBED_MODEL`, default `text-embedding-004`, 768 dimensions | `app/config.py`, `app/embeddings.py` |
| Email | `EMAIL_PROVIDER` code default `resend`; supports `resend`, `brevo`, `smtp`; `render.yaml` sets `brevo` | `app/config.py`, `app/emailer.py`, `render.yaml` |
| Database and vectors | PostgreSQL with `pgvector`; 768-dim `vector` columns and HNSW indexes | `migrations/001`, `002`, `004` |

Chat provider selection in `_call_gemini`:

- If both `NVIDIA_API_KEY` and a non-empty `NVIDIA_BASE_URL` are set, it POSTs to
  `{NVIDIA_BASE_URL}/chat/completions` with the Bearer key, `model=model_name`,
  `temperature=0`, `max_tokens=512`, and system+user messages. On any exception it returns
  an empty string, which the pipeline treats as a failure.
- Otherwise, if `GEMINI_API_KEY` is missing or starts with `your_`, it uses deterministic
  simulated responses for tests and offline use.
- Otherwise it calls Gemini `generate_content` with the model, `system_instruction`, and
  `temperature=0.0`.

`model_name` is `ANSWER_MODEL` for answer generation and `CHECK_MODEL` for classification
and grounding.

Email: `EMAIL_PROVIDER` defaults to `resend` in `app/config.py`. `render.yaml` sets it to
`brevo` for production. `app/emailer.py` also supports `smtp`.

---

## 12. Environment

Required at application startup: `DATABASE_URL`, `SECRET_KEY`.

Required for migrations: `MIGRATION_DATABASE_URL`, `APP_USER_PASSWORD`.

Optional application variables: `COOKIE_SECURE`, `GEMINI_API_KEY`, `NVIDIA_API_KEY`,
`NVIDIA_BASE_URL`, `ANSWER_MODEL`, `CHECK_MODEL`, `EMBED_MODEL`, `EMAIL_PROVIDER`,
`RESEND_API_KEY`, `BREVO_API_KEY`, `MAIL_FROM`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`,
`SMTP_PASSWORD`, `APP_BASE_URL`, `LESSON_THRESHOLD`, `KNOWLEDGE_THRESHOLD`,
`DAILY_AI_BUDGET_PER_CLINIC`.

Demo seed only: `DEMO_ADMIN_PASSWORD`, `DEMO_WEBHOOK_SECRET`.

---

## 13. Tests

| Area | Test files |
|---|---|
| Tenancy and isolation | `test_isolation.py`, `test_db_tenant.py`, `test_chat_tenant.py`, `test_tenant_isolation_real_db.py`, `test_secrets.py`, `test_cookie_security.py` |
| Confidence and grounding | `test_confidence_limit.py`, `test_grounding_strict.py`, `test_classify_fallback.py` |
| Pending and digests | `test_pending.py`, `test_pending_wait.py`, `test_pending_summary.py`, `test_weekly_summary.py`, `test_weekly_button.py` |
| Emergency routing | `test_emergency_routing.py`, `test_urgent.py` |
| Email | `test_emailer_brevo.py`, `test_emailer_safe.py`, `test_email_html_escaping.py`, `test_email_validation.py` |
| Public API | `test_api.py`, `test_admin_api_session.py` |
| UI skins and layout | `test_ui_skins.py`, `test_responsive.py` |
| Knowledge, learning and other flows | `test_rag.py`, `test_learning.py`, `test_locked_answers.py`, `test_after_hours.py`, `test_appointments.py`, `test_history.py`, `test_patient_ratings.py`, `test_bad_reasons.py`, `test_analytics_top5.py`, `test_suggestions.py`, `test_language.py`, `test_receptionist.py`, `test_csv_downloads.py`, `test_lesson_uses.py`, `test_settings_save.py`, `test_source_line.py`, `test_privacy.py`, `test_embed.py`, `test_migrate_script.py`, `test_seed_demo_safety.py`, `test_worker_resilience.py` |

---

## 14. Discrepancies



1. **Embed routes — documented.** Code: `/embed.js` and `/embed/{slug}` are defined in `app/embed.py`; `app/main.py` only includes the router. Known differences from the README: `15_UPDATES.md` Update 5 names `app/main.py` as the route file.

2. **Suggested questions — documented.** Code: `get_suggestions` is in `app/chat.py`; `/embed/{slug}/suggestions` delegates to it. `app/learning.py` does not implement suggestions. Known differences from the README: `15_UPDATES.md` Update 12 lists `app/learning.py`.

3. **Morning digest — documented.** Code: `send_morning_digest` and `send_all_morning_digests` are in `app/scheduled.py`, invoked by `scripts/run_scheduled.py`. `app/emailer.py` only provides `send_email`. Known differences from the README: `15_UPDATES.md` Update 8 lists `app/emailer.py` for the digest.

4. **API question masking — open.** Code: the chat and embed path stores `mask_contacts(question_text)`. `POST /api/v1/ask` inserts the raw `question_text` and never calls `mask_contacts`, so API-submitted questions are stored unmasked. This is an open privacy issue, not masked behavior. Known differences from the README: README Update 10 says contacts are masked before questions are stored.

5. **`emergency_number` — open.** Code: Settings collects and stores `clinics.emergency_number`, but `build_emergency_message` reads only `clinics.phone`. The emergency number is never used in a reply. Known differences from the README: README Update 3 and the Settings UI present the emergency number as part of urgent handling.

6. **Chat model provider — documented.** Code: `_call_gemini` uses NVIDIA when `NVIDIA_API_KEY` and a non-empty `NVIDIA_BASE_URL` are both set; otherwise it uses Gemini when `GEMINI_API_KEY` is present and does not start with `your_`; otherwise it returns deterministic simulated responses. NVIDIA failures return an empty string and fall through the normal failure path. Known differences from the README: README describes Gemini only and omits the NVIDIA path.

7. **Email provider default — documented.** Code: `app/config.py` defaults `EMAIL_PROVIDER` to `resend`; `render.yaml` sets it to `brevo` for production; `app/emailer.py` supports `resend`, `brevo` and `smtp`. Known differences from the README: README says production uses Brevo and does not state that the code default is Resend.

8. **Admin Bad rating and lessons — documented.** Code: `rate_answer` requires a Bad rating to include either a non-empty `correct_answer` or a non-empty `comment`, plus a reason. It then creates a lesson using whatever corrected answer or comment was supplied. Known differences from the README: README section 4a says a corrected answer is required.

9. **`15_UPDATES.md` scope — documented.** Code/state: README documents Updates 1–20; `15_UPDATES.md` is titled "15 Updates" and stops at Update 15. Known differences from the README: `15_UPDATES.md` is incomplete relative to README.

10. **After-hours behavior — documented.** Code: `answer_question` prepares an after-hours reply inside the fallback result. That text is used only when the final result is a fallback (budget, medical/abuse, no chunks, low similarity, empty answer, grounding failure, or confidence below the limit). Smalltalk returns a fixed greeting, lessons return the lesson, AI answers return the generated answer, locked answers return the locked body, and urgent returns the emergency message. Known differences from the README: README Update 8 implies all after-hours questions get a next-opening reply.

11. **`answers.model` — documented.** Code: the column exists in `003_chat_and_questions.sql`, but application inserts in `app/chat.py`, `app/api_v1.py` and `app/learning.py` never populate it. Known differences from the README: the README schema lists the column, but the app never writes it.
