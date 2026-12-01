BEGIN;

CREATE OR REPLACE FUNCTION create_receptionist(
  p_clinic_id uuid,
  p_email text,
  p_password_hash text
)
RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER AS $$
DECLARE
  v_admin_id uuid;
BEGIN
  INSERT INTO admin_users (clinic_id, email, password_hash, role)
  VALUES (p_clinic_id, lower(p_email), p_password_hash, 'receptionist')
  RETURNING id INTO v_admin_id;

  RETURN v_admin_id;
END;
$$;

GRANT EXECUTE ON FUNCTION create_receptionist(uuid, text, text) TO app_user;

COMMIT;
