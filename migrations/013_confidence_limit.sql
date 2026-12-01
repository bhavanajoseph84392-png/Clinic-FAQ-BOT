BEGIN;
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS confidence_limit int NOT NULL DEFAULT 70;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conname = 'clinics_confidence_limit_check'
  ) THEN
    ALTER TABLE clinics
      ADD CONSTRAINT clinics_confidence_limit_check
      CHECK (confidence_limit BETWEEN 0 AND 100);
  END IF;
END
$$;

COMMIT;
