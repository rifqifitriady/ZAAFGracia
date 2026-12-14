-- ZAAF Gracia control plane C1: initial schema (spec §5.1).
-- Applied by gateway_control.store.migrate in one transaction. Never edit after release: the runner
-- refuses a database whose recorded checksum differs from this file.

CREATE TABLE deployment_sets (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL UNIQUE CHECK (name ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE drafts (
    set_id uuid PRIMARY KEY REFERENCES deployment_sets (id),
    version bigint NOT NULL DEFAULT 0 CHECK (version >= 0),
    document bytea NULL CHECK (document IS NULL OR octet_length(document) <= 4194304),
    updated_by text NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE validations (
    set_id uuid NOT NULL REFERENCES deployment_sets (id),
    content_sha256 bytea NOT NULL CHECK (octet_length(content_sha256) = 32),
    gatewayd_version text NOT NULL CHECK (gatewayd_version <> ''),
    valid boolean NOT NULL,
    errors jsonb NOT NULL CHECK (jsonb_typeof(errors) = 'array' AND jsonb_array_length(errors) <= 200),
    checked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (set_id, content_sha256, gatewayd_version)
);

CREATE TABLE revisions (
    set_id uuid NOT NULL REFERENCES deployment_sets (id),
    generation bigint NOT NULL CHECK (generation > 0),
    content_sha256 bytea NOT NULL CHECK (octet_length(content_sha256) = 32),
    document bytea NOT NULL CHECK (octet_length(document) <= 4194304),
    published_by text NOT NULL,
    published_at timestamptz NOT NULL DEFAULT now(),
    draft_version bigint NOT NULL,
    PRIMARY KEY (set_id, generation),
    -- The hash a node and an auditor see is always the hash of the stored bytes.
    CONSTRAINT revisions_sha_matches_document CHECK (content_sha256 = sha256(document))
);

CREATE TABLE audit_log (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ts timestamptz NOT NULL DEFAULT now(),
    actor text NOT NULL,
    role text NULL CHECK (role IN ('viewer', 'editor', 'publisher', 'admin')),
    action text NOT NULL,
    set_id uuid NULL REFERENCES deployment_sets (id),
    result text NOT NULL CHECK (result IN ('ok', 'invalid', 'denied', 'conflict', 'error')),
    request_id uuid NOT NULL,
    details jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(details) = 'object')
);

CREATE INDEX audit_log_set_id_id ON audit_log (set_id, id);

CREATE TABLE outbox (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    set_id uuid NOT NULL,
    generation bigint NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    delivered_at timestamptz NULL,
    CONSTRAINT outbox_set_generation UNIQUE (set_id, generation),
    FOREIGN KEY (set_id, generation) REFERENCES revisions (set_id, generation)
);

CREATE INDEX outbox_undelivered ON outbox (id) WHERE delivered_at IS NULL;

CREATE TABLE role_assignments (
    subject text NOT NULL CHECK (char_length(subject) BETWEEN 1 AND 255),
    set_id uuid NULL REFERENCES deployment_sets (id),
    role text NOT NULL CHECK (role IN ('viewer', 'editor', 'publisher', 'admin')),
    granted_by text NOT NULL,
    ts timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT role_assignments_scope UNIQUE NULLS NOT DISTINCT (subject, set_id)
);

-- A revision's generation is exactly the set's current max + 1 (or 1): gapless, never reused.
CREATE FUNCTION revisions_next_generation() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    expected bigint;
BEGIN
    SELECT coalesce(max(generation), 0) + 1 INTO expected FROM revisions WHERE set_id = NEW.set_id;
    IF NEW.generation <> expected THEN
        RAISE EXCEPTION USING ERRCODE = 'check_violation',
            MESSAGE = 'revisions.generation must be the current generation plus one';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER revisions_generation BEFORE INSERT ON revisions
    FOR EACH ROW EXECUTE FUNCTION revisions_next_generation();

-- Revisions and the audit log are append-only.
CREATE FUNCTION reject_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION USING ERRCODE = 'restrict_violation', MESSAGE = TG_TABLE_NAME || ' is append-only';
END
$$;

CREATE TRIGGER revisions_append_only BEFORE UPDATE OR DELETE ON revisions
    FOR EACH ROW EXECUTE FUNCTION reject_change();
CREATE TRIGGER revisions_no_truncate BEFORE TRUNCATE ON revisions
    FOR EACH STATEMENT EXECUTE FUNCTION reject_change();
CREATE TRIGGER audit_log_append_only BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION reject_change();
CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION reject_change();

-- A deployment set's id and name never change: role_mapping.sets is keyed by name, so a rename
-- would silently move per-set claim grants to another set.
CREATE FUNCTION reject_set_rename() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION USING ERRCODE = 'restrict_violation',
        MESSAGE = 'deployment_sets.id and deployment_sets.name are immutable';
END
$$;

CREATE TRIGGER deployment_sets_immutable BEFORE UPDATE OF id, name ON deployment_sets
    FOR EACH ROW WHEN (OLD.id IS DISTINCT FROM NEW.id OR OLD.name IS DISTINCT FROM NEW.name)
    EXECUTE FUNCTION reject_set_rename();

-- Outbox rows are marked delivered, never deleted (spec §10): the delivery history is the record
-- that every generation reached the distributor.
CREATE FUNCTION reject_outbox_delete() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION USING ERRCODE = 'restrict_violation', MESSAGE = 'outbox rows are never deleted';
END
$$;

CREATE TRIGGER outbox_no_delete BEFORE DELETE ON outbox
    FOR EACH ROW EXECUTE FUNCTION reject_outbox_delete();
CREATE TRIGGER outbox_no_truncate BEFORE TRUNCATE ON outbox
    FOR EACH STATEMENT EXECUTE FUNCTION reject_outbox_delete();
