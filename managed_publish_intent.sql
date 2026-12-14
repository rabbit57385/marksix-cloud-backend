-- Apply separately as Mark Six schema owner. Grant only SELECT, INSERT and
-- column UPDATE(complete) to the verified managed publisher runtime role.
BEGIN;
SET LOCAL lock_timeout = '2s';
CREATE TABLE marksix.managed_publish_intent (
    generation bigint PRIMARY KEY CHECK (generation > 0),
    owner text NOT NULL CHECK (owner IN ('mac', 'github')),
    epoch bigint NOT NULL CHECK (epoch > 0),
    predecessor_etag text NOT NULL,
    successor bytea NOT NULL,
    complete boolean NOT NULL DEFAULT false
);
REVOKE ALL ON marksix.managed_publish_intent FROM PUBLIC;
CREATE UNIQUE INDEX marksix_managed_publish_one_pending
ON marksix.managed_publish_intent (complete) WHERE NOT complete;
CREATE OR REPLACE FUNCTION marksix.lock_central_writer_lease()
RETURNS TABLE(owner text, epoch bigint, live boolean)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
    SELECT gate.owner, gate.epoch, gate.enforced AND gate.expires_at > clock_timestamp()
    FROM marksix.central_writer_lease AS gate WHERE gate.singleton FOR SHARE
$$;
REVOKE ALL ON FUNCTION marksix.lock_central_writer_lease() FROM PUBLIC;
COMMIT;
