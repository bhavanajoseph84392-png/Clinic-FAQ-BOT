BEGIN;

CREATE TABLE IF NOT EXISTS appointments (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  clinic_id uuid NOT NULL REFERENCES clinics(id) ON DELETE CASCADE,
  name text NOT NULL,
  phone text,
  preferred_time text NOT NULL,
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'confirmed')),
  patient_email text,
  session_id uuid REFERENCES patient_sessions(id) ON DELETE SET NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_appointments_clinic_status_created
  ON appointments (clinic_id, status, created_at DESC);

ALTER TABLE appointments ENABLE ROW LEVEL SECURITY;
ALTER TABLE appointments FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON appointments;
CREATE POLICY tenant_isolation ON appointments
  USING (clinic_id = nullif(current_setting('app.clinic_id', true), '')::uuid)
  WITH CHECK (clinic_id = nullif(current_setting('app.clinic_id', true), '')::uuid);

GRANT SELECT, INSERT, UPDATE, DELETE ON appointments TO app_user;

ALTER TABLE patient_sessions ADD COLUMN IF NOT EXISTS booking_state jsonb;

CREATE OR REPLACE FUNCTION session_by_token_hash(p_hash text) RETURNS SETOF patient_sessions
LANGUAGE sql SECURITY DEFINER AS $$
  SELECT * FROM patient_sessions WHERE token_hash = p_hash AND expires_at > now();
$$;

COMMIT;
