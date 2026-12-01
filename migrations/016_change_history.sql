BEGIN;

CREATE TABLE IF NOT EXISTS change_history (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  clinic_id uuid NOT NULL REFERENCES clinics(id) ON DELETE CASCADE,
  entity_type text NOT NULL CHECK (entity_type IN ('knowledge', 'lesson')),
  entity_id uuid NOT NULL,
  action text NOT NULL CHECK (action IN ('edit', 'delete', 'toggle', 'undo')),
  before_state jsonb,
  after_state jsonb,
  changed_by text,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_change_history_clinic_created
  ON change_history (clinic_id, created_at DESC);

ALTER TABLE change_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE change_history FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON change_history;
CREATE POLICY tenant_isolation ON change_history
  USING (clinic_id = nullif(current_setting('app.clinic_id', true), '')::uuid)
  WITH CHECK (clinic_id = nullif(current_setting('app.clinic_id', true), '')::uuid);

GRANT SELECT, INSERT ON change_history TO app_user;

COMMIT;
