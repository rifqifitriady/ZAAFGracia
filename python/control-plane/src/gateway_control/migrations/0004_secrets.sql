-- ZAAF Gracia control plane E2a: secret storage and the secret pins of a revision (E2 spec 9.2).
-- Adds tables; no earlier table or column changes meaning. Never edit after release: the runner
-- refuses a database whose recorded checksum differs from this file.

CREATE TABLE secrets (
    set_id uuid NOT NULL REFERENCES deployment_sets (id),
    secret_id text NOT NULL CHECK (secret_id ~ '^[a-z][a-z0-9-]{0,62}$'),
    kind text NOT NULL CHECK (kind IN ('tls_private_key', 'tls_certificate', 'ca_bundle', 'client_secret')),
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (set_id, secret_id)
);

-- One row per version. The value is envelope ciphertext: AES-256-GCM under a random data key
-- (`ciphertext`, `nonce`), the data key AES-256-GCM-wrapped under the key-encryption key named by
-- `kek_id` (`wrapped_key`, `wrap_nonce`). Only the wrapping may change (key rotation), and the two
-- timestamps that retire or revoke a version. The version is an integer; a node receives it as its
-- decimal text, which always fits the version rule of the bundle (ASCII letters, digits, `.`, `_`, `-`; 1 to 64).
CREATE TABLE secret_versions (
    set_id uuid NOT NULL,
    secret_id text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    media_type text NOT NULL CHECK (media_type IN ('application/x-pem-file', 'application/octet-stream')),
    sha256 bytea NOT NULL CHECK (octet_length(sha256) = 32),
    ciphertext bytea NOT NULL CHECK (octet_length(ciphertext) BETWEEN 17 AND 1048592),  -- 1 byte to 1 MiB, plus the 16-byte tag
    nonce bytea NOT NULL CHECK (octet_length(nonce) = 12),
    wrapped_key bytea NOT NULL CHECK (octet_length(wrapped_key) = 48),  -- a 32-byte data key plus the 16-byte tag
    wrap_nonce bytea NOT NULL CHECK (octet_length(wrap_nonce) = 12),
    kek_id text NOT NULL CHECK (kek_id ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    retired_at timestamptz NULL,
    revoked_at timestamptz NULL,
    revoked_by text NULL,
    CHECK ((revoked_at IS NULL) = (revoked_by IS NULL)),
    PRIMARY KEY (set_id, secret_id, version),
    -- Lets `revision_secrets` reference a version together with its digest.
    UNIQUE (set_id, secret_id, version, sha256),
    FOREIGN KEY (set_id, secret_id) REFERENCES secrets (set_id, secret_id)
);

CREATE FUNCTION secret_versions_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.set_id, NEW.secret_id, NEW.version, NEW.media_type, NEW.sha256, NEW.ciphertext, NEW.nonce,
        NEW.created_by, NEW.created_at)
       IS DISTINCT FROM
       (OLD.set_id, OLD.secret_id, OLD.version, OLD.media_type, OLD.sha256, OLD.ciphertext, OLD.nonce,
        OLD.created_by, OLD.created_at) THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation',
            MESSAGE = 'secret_versions: only the key wrapping, retired_at and revoked_at may change';
    END IF;
    IF OLD.revoked_at IS NOT NULL
       AND (NEW.revoked_at, NEW.revoked_by) IS DISTINCT FROM (OLD.revoked_at, OLD.revoked_by) THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation', MESSAGE = 'secret_versions: a revocation is final';
    END IF;
    IF OLD.retired_at IS NOT NULL AND NEW.retired_at IS DISTINCT FROM OLD.retired_at THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation', MESSAGE = 'secret_versions: a retirement is final';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER secret_versions_immutable BEFORE UPDATE ON secret_versions
    FOR EACH ROW EXECUTE FUNCTION secret_versions_immutable();

-- Which secret versions a revision pins, written in the publish transaction. A secret change is a
-- change of the revision, so it cannot hide behind an identical document hash (TD 11).
CREATE TABLE revision_secrets (
    set_id uuid NOT NULL,
    generation bigint NOT NULL,
    secret_id text NOT NULL,
    version integer NOT NULL,
    sha256 bytea NOT NULL CHECK (octet_length(sha256) = 32),
    PRIMARY KEY (set_id, generation, secret_id),
    FOREIGN KEY (set_id, generation) REFERENCES revisions (set_id, generation),
    -- The digest is the pinned version's own digest, so a pin cannot name bytes the version does not hold.
    FOREIGN KEY (set_id, secret_id, version, sha256) REFERENCES secret_versions (set_id, secret_id, version, sha256)
);

-- Which revisions pin a version (the delete check and the questions an operator asks before revoking).
CREATE INDEX revision_secrets_by_version ON revision_secrets (set_id, secret_id, version);

CREATE TRIGGER revision_secrets_append_only BEFORE UPDATE OR DELETE ON revision_secrets
    FOR EACH ROW EXECUTE FUNCTION reject_change();
CREATE TRIGGER revision_secrets_no_truncate BEFORE TRUNCATE ON revision_secrets
    FOR EACH STATEMENT EXECUTE FUNCTION reject_change();

-- Why the distributor holds a node back from the revision it should run (Task 15). Cleared when the
-- stream connects and when a snapshot is sent.
ALTER TABLE node_status ADD COLUMN held_reason text NULL
    CHECK (held_reason IS NULL OR held_reason IN ('secret_revoked', 'secret_provider_missing', 'secret_unavailable', 'tls_version'));
