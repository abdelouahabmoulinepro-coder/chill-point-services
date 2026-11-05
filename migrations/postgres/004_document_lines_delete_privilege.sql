DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'chill_point_app') THEN
        EXECUTE 'GRANT DELETE ON TABLE document_lines TO chill_point_app';
    END IF;
END
$$;
