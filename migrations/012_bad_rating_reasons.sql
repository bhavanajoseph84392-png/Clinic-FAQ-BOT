BEGIN;
ALTER TABLE ratings ADD COLUMN IF NOT EXISTS bad_reason text;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conname = 'ratings_bad_reason_check'
  ) THEN
    ALTER TABLE ratings
      ADD CONSTRAINT ratings_bad_reason_check
      CHECK (bad_reason IS NULL OR bad_reason IN ('wrong', 'incomplete', 'unclear'));
  END IF;
END
$$;

CREATE INDEX IF NOT EXISTS idx_ratings_clinic_bad_reason
  ON ratings (clinic_id, bad_reason)
  WHERE bad_reason IS NOT NULL;

COMMIT;
