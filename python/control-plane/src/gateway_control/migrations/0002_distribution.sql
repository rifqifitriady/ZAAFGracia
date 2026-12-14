-- ZAAF Gracia control plane C2: distribution and node enrollment (C2 spec §8).
-- Adds tables only; no C1 table or column changes meaning. Never edit after release: the runner
-- refuses a database whose recorded checksum differs from this file.

-- One epoch per deployment set, from 1. Only `POST .../fence` raises it; nothing lowers or deletes it.
CREATE TABLE set_epochs (
    set_id uuid PRIMARY KEY REFERENCES deployment_sets (id),
    epoch bigint NOT NULL CHECK (epoch >= 1),
    updated_by text NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

INSERT INTO set_epochs (set_id, epoch) SELECT id, 1 FROM deployment_sets;

-- C1 code creates sets unchanged: the epoch row follows by trigger.
CREATE FUNCTION set_epochs_create() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO set_epochs (set_id, epoch) VALUES (NEW.id, 1);
    RETURN NEW;
END
$$;

CREATE TRIGGER deployment_sets_epoch AFTER INSERT ON deployment_sets
    FOR EACH ROW EXECUTE FUNCTION set_epochs_create();

CREATE FUNCTION set_epochs_only_increase() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.set_id <> OLD.set_id OR NEW.epoch <= OLD.epoch THEN
        RAISE EXCEPTION USING ERRCODE = 'check_violation', MESSAGE = 'set_epochs.epoch only increases';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER set_epochs_increase BEFORE UPDATE ON set_epochs
    FOR EACH ROW EXECUTE FUNCTION set_epochs_only_increase();
CREATE TRIGGER set_epochs_no_delete BEFORE DELETE ON set_epochs
    FOR EACH ROW EXECUTE FUNCTION reject_change();
CREATE TRIGGER set_epochs_no_truncate BEFORE TRUNCATE ON set_epochs
    FOR EACH STATEMENT EXECUTE FUNCTION reject_change();

-- node id -> deployment set. A node is moved by DELETE then INSERT (and a node restart).
CREATE TABLE node_identities (
    node_id text PRIMARY KEY CHECK (node_id ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    set_id uuid NOT NULL REFERENCES deployment_sets (id),
    description text NULL CHECK (description IS NULL OR char_length(description) <= 256),
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_by text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX node_identities_set_node ON node_identities (set_id, node_id);

CREATE FUNCTION node_identities_keep_set() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.set_id <> OLD.set_id OR NEW.node_id <> OLD.node_id THEN
        RAISE EXCEPTION USING ERRCODE = 'check_violation', MESSAGE = 'node_identities.set_id is immutable';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER node_identities_set_immutable BEFORE UPDATE ON node_identities
    FOR EACH ROW EXECUTE FUNCTION node_identities_keep_set();

-- The distributor closes a deleted node's stream within 1 s (and re-checks every 60 s).
CREATE FUNCTION node_identities_notify() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('gateway_control_registry', CASE WHEN TG_OP = 'DELETE' THEN OLD.node_id ELSE NEW.node_id END);
    RETURN NULL;
END
$$;

CREATE TRIGGER node_identities_registry AFTER INSERT OR DELETE ON node_identities
    FOR EACH ROW EXECUTE FUNCTION node_identities_notify();

-- Per-node convergence, written only by the distributor.
CREATE TABLE node_status (
    node_id text PRIMARY KEY REFERENCES node_identities (node_id) ON DELETE CASCADE,
    connected boolean NOT NULL DEFAULT false,
    connected_at timestamptz NULL,
    disconnected_at timestamptz NULL,
    last_seen_at timestamptz NULL,
    runtime_version text NULL,
    capabilities text[] NOT NULL DEFAULT '{}',
    payload_formats text[] NOT NULL DEFAULT '{}',
    cert_serial text NULL,
    cert_not_after timestamptz NULL,
    reported_epoch bigint NULL,
    reported_generation bigint NULL,
    reported_sha256 bytea NULL,
    active_epoch bigint NULL,
    active_generation bigint NULL,
    active_sha256 bytea NULL,
    last_sent_epoch bigint NULL,
    last_sent_generation bigint NULL,
    last_sent_at timestamptz NULL,
    last_result text NULL CHECK (last_result IN ('ack', 'nack')),
    last_result_epoch bigint NULL,
    last_result_generation bigint NULL,
    last_result_at timestamptz NULL,
    last_errors jsonb NOT NULL DEFAULT '[]'
        CHECK (jsonb_typeof(last_errors) = 'array' AND jsonb_array_length(last_errors) <= 200),
    compatibility text NOT NULL DEFAULT 'unknown' CHECK (compatibility IN ('unknown', 'compatible', 'incompatible')),
    missing_capabilities text[] NOT NULL DEFAULT '{}'
);
