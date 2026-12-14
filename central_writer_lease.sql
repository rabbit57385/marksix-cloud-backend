-- Explicit Mark Six-only provisioning. Never called by startup or CI.
BEGIN;
CREATE TABLE marksix.central_writer_lease (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    enforced boolean NOT NULL DEFAULT false,
    owner text CHECK(owner IN ('mac', 'github')),
    epoch bigint NOT NULL DEFAULT 0 CHECK(epoch >= 0),
    expires_at timestamptz NOT NULL DEFAULT '-infinity'
);
INSERT INTO marksix.central_writer_lease DEFAULT VALUES;

CREATE FUNCTION marksix.require_central_writer_lease() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    gate marksix.central_writer_lease%ROWTYPE;
BEGIN
    SELECT * INTO STRICT gate FROM marksix.central_writer_lease WHERE singleton FOR SHARE;
    IF gate.enforced AND (
          gate.owner IS NULL
          OR gate.owner IS DISTINCT FROM current_setting('marksix.writer_owner', true)
          OR gate.epoch::text IS DISTINCT FROM current_setting('marksix.writer_epoch', true)
          OR gate.expires_at <= clock_timestamp()
       ) THEN
        RAISE EXCEPTION 'Mark Six writer lease rejected' USING ERRCODE='55000';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION marksix.require_central_writer_lease() FROM PUBLIC;
CREATE CONSTRAINT TRIGGER marksix_central_writer_draw_commit
AFTER INSERT OR UPDATE OR DELETE ON marksix.draws
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
EXECUTE FUNCTION marksix.require_central_writer_lease();
CREATE CONSTRAINT TRIGGER marksix_central_writer_state_commit
AFTER INSERT OR UPDATE OR DELETE ON marksix.draw_sync_state
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
EXECUTE FUNCTION marksix.require_central_writer_lease();
CREATE FUNCTION marksix.lock_central_writer_lease()
RETURNS TABLE(owner text, epoch bigint, live boolean)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
    SELECT gate.owner, gate.epoch, gate.expires_at > clock_timestamp()
    FROM marksix.central_writer_lease AS gate WHERE gate.singleton FOR SHARE
$$;
REVOKE ALL ON FUNCTION marksix.lock_central_writer_lease() FROM PUBLIC;
COMMIT;
-- Grant EXECUTE on lock_central_writer_lease() to the verified runtime role.
-- Only the authorized coordinator may update the lease singleton.
