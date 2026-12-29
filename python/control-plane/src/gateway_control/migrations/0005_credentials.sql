-- ZAAF Gracia control plane E2b2: API key sets, consumers, credentials and the credential channel
-- (E2 spec 10.2). Adds tables; no earlier table changes meaning, except that `node_status.held_reason`
-- accepts one more value. Never edit after release: the runner refuses a database whose recorded
-- checksum differs from this file.

-- A key set is the unit a policy names and a node receives. `generation` rises by one in the
-- transaction of every change below; the epoch is read live from `set_epochs` when a message is built.
-- A deleted key set keeps its row (`deleted_at`): its id is never reused, because a node remembers the
-- generation it reached under that id and a new set would start below it.
CREATE TABLE key_sets (
    set_id uuid NOT NULL REFERENCES deployment_sets (id),
    id text NOT NULL CHECK (id ~ '^[a-z][a-z0-9-]{0,62}$'),
    kind text NOT NULL CHECK (kind = 'api_key'),
    max_lifetime_days integer NOT NULL DEFAULT 366 CHECK (max_lifetime_days BETWEEN 1 AND 1830),
    generation bigint NOT NULL DEFAULT 1 CHECK (generation >= 1),
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    deleted_at timestamptz NULL,
    PRIMARY KEY (set_id, id)
);

-- The key of the verifier MAC, one row per version, sealed like a secret value (envelope under the
-- key-encryption key). Only `retired_at` and the key wrapping (KEK rotation) may change.
CREATE TABLE verifier_keys (
    set_id uuid NOT NULL,
    key_set text NOT NULL,
    vk_version integer NOT NULL CHECK (vk_version > 0),
    ciphertext bytea NOT NULL CHECK (octet_length(ciphertext) = 48),  -- 32 key bytes plus the 16-byte tag
    nonce bytea NOT NULL CHECK (octet_length(nonce) = 12),
    wrapped_key bytea NOT NULL CHECK (octet_length(wrapped_key) = 48),
    wrap_nonce bytea NOT NULL CHECK (octet_length(wrap_nonce) = 12),
    kek_id text NOT NULL CHECK (kek_id ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    retired_at timestamptz NULL,
    PRIMARY KEY (set_id, key_set, vk_version),
    FOREIGN KEY (set_id, key_set) REFERENCES key_sets (set_id, id)
);

CREATE FUNCTION verifier_keys_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.set_id, NEW.key_set, NEW.vk_version, NEW.ciphertext, NEW.nonce, NEW.created_at)
       IS DISTINCT FROM (OLD.set_id, OLD.key_set, OLD.vk_version, OLD.ciphertext, OLD.nonce, OLD.created_at) THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation',
            MESSAGE = 'verifier_keys: only the key wrapping and retired_at may change';
    END IF;
    IF OLD.retired_at IS NOT NULL AND NEW.retired_at IS DISTINCT FROM OLD.retired_at THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation', MESSAGE = 'verifier_keys: a retirement is final';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER verifier_keys_immutable BEFORE UPDATE ON verifier_keys
    FOR EACH ROW EXECUTE FUNCTION verifier_keys_immutable();
CREATE TRIGGER verifier_keys_no_delete BEFORE DELETE ON verifier_keys
    FOR EACH ROW EXECUTE FUNCTION reject_change();

-- A scope or role of a consumer: 1 to 32 bytes of visible ASCII (no space, no control character),
-- the rule the node applies when it loads a credential set. A NULL element is refused as well.
CREATE FUNCTION claims_ok(claims text[]) RETURNS boolean LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT coalesce(bool_and(v IS NOT NULL AND v ~ '^[!-~]{1,32}$'), true) FROM unnest(claims) AS v
$$;

-- A principal of a key set. Soft-deleted, so an id is not reused. The limits of spec 4.3 are repeated
-- here; the per-consumer and per-set counts are checked by the API under a lock on the key set row.
CREATE TABLE consumers (
    set_id uuid NOT NULL,
    key_set text NOT NULL,
    id text NOT NULL CHECK (id ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    tenant text NOT NULL DEFAULT 'default' CHECK (tenant ~ '^[a-z][a-z0-9-]{0,62}$'),
    description text NULL CHECK (description IS NULL OR char_length(description) <= 256),
    scopes text[] NOT NULL DEFAULT '{}' CHECK (cardinality(scopes) <= 8 AND claims_ok(scopes)),
    roles text[] NOT NULL DEFAULT '{}' CHECK (cardinality(roles) <= 8 AND claims_ok(roles)),
    disabled boolean NOT NULL DEFAULT false,
    deleted_at timestamptz NULL,
    version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (octet_length(array_to_string(scopes, '')) + octet_length(array_to_string(roles, '')) <= 512),
    PRIMARY KEY (set_id, key_set, id),
    FOREIGN KEY (set_id, key_set) REFERENCES key_sets (set_id, id)
);

-- One row per key: the verifier, never the secret. Only a shortened expiry, the revocation and the
-- replacement mark may change.
CREATE TABLE credentials (
    set_id uuid NOT NULL,
    key_set text NOT NULL,
    lookup_id bytea NOT NULL CHECK (octet_length(lookup_id) = 10),
    consumer text NOT NULL,
    vk_version integer NOT NULL,
    mac bytea NOT NULL CHECK (octet_length(mac) = 32),
    description text NULL CHECK (description IS NULL OR char_length(description) <= 256),
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz NULL,
    revoked_by text NULL,
    replaced_by bytea NULL CHECK (replaced_by IS NULL OR octet_length(replaced_by) = 10),
    CHECK ((revoked_at IS NULL) = (revoked_by IS NULL)),
    PRIMARY KEY (set_id, lookup_id),
    FOREIGN KEY (set_id, key_set, consumer) REFERENCES consumers (set_id, key_set, id),
    FOREIGN KEY (set_id, key_set, vk_version) REFERENCES verifier_keys (set_id, key_set, vk_version)
);

CREATE INDEX credentials_by_consumer ON credentials (set_id, key_set, consumer);

CREATE FUNCTION credentials_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.set_id, NEW.key_set, NEW.lookup_id, NEW.consumer, NEW.vk_version, NEW.mac, NEW.description,
        NEW.created_by, NEW.created_at)
       IS DISTINCT FROM
       (OLD.set_id, OLD.key_set, OLD.lookup_id, OLD.consumer, OLD.vk_version, OLD.mac, OLD.description,
        OLD.created_by, OLD.created_at) THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation',
            MESSAGE = 'credentials: only expires_at, the revocation and replaced_by may change';
    END IF;
    IF NEW.expires_at > OLD.expires_at THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation', MESSAGE = 'credentials: an expiry can only be shortened';
    END IF;
    IF OLD.revoked_at IS NOT NULL
       AND (NEW.revoked_at, NEW.revoked_by, NEW.expires_at) IS DISTINCT FROM (OLD.revoked_at, OLD.revoked_by, OLD.expires_at) THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation', MESSAGE = 'credentials: a revocation is final';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER credentials_immutable BEFORE UPDATE ON credentials
    FOR EACH ROW EXECUTE FUNCTION credentials_immutable();
CREATE TRIGGER credentials_no_delete BEFORE DELETE ON credentials
    FOR EACH ROW EXECUTE FUNCTION reject_change();
CREATE TRIGGER credentials_no_truncate BEFORE TRUNCATE ON credentials
    FOR EACH STATEMENT EXECUTE FUNCTION reject_change();

-- Credentials not yet expired, revoked ones included (a tombstone keeps its slot until its expiry),
-- may not pass 10,000 per key set. The key set row is locked first, so two concurrent inserts are
-- counted one after the other (the count is a later statement and sees the other insert once it
-- committed); a writer that already holds that row loses nothing. The count runs once per inserted row.
CREATE FUNCTION credentials_cap() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM key_sets WHERE set_id = NEW.set_id AND id = NEW.key_set FOR NO KEY UPDATE;
    IF (SELECT count(*) FROM credentials
        WHERE set_id = NEW.set_id AND key_set = NEW.key_set AND expires_at > now()) >= 10000 THEN
        RAISE EXCEPTION USING ERRCODE = 'check_violation', MESSAGE = 'credential_set_full';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER credentials_cap BEFORE INSERT ON credentials
    FOR EACH ROW EXECUTE FUNCTION credentials_cap();

-- The changelog a delta is built from: one row per operation, in the transaction of the change.
-- `ref` names what changed (a lookup id in text form, a consumer id or a verifier key version). Rows
-- older than 5,000 generations of a key set are pruned by the distributor.
CREATE TABLE credential_changes (
    set_id uuid NOT NULL,
    key_set text NOT NULL,
    generation bigint NOT NULL CHECK (generation >= 2),  -- a key set starts at generation 1; the first change makes 2
    seq smallint NOT NULL CHECK (seq >= 0),
    op text NOT NULL CHECK (op IN ('upsert_credential', 'remove_credential', 'revoke', 'upsert_consumer', 'remove_consumer', 'vk_add', 'vk_retire')),
    ref text NOT NULL CHECK (char_length(ref) BETWEEN 1 AND 64),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (set_id, key_set, generation, seq),
    FOREIGN KEY (set_id, key_set) REFERENCES key_sets (set_id, id)
);

CREATE TRIGGER credential_changes_no_update BEFORE UPDATE ON credential_changes
    FOR EACH ROW EXECUTE FUNCTION reject_change();

-- A node's set never changes (node_identities_keep_set), so (node_id, set_id) names the node in its set.
ALTER TABLE node_identities ADD CONSTRAINT node_identities_node_set UNIQUE (node_id, set_id);

-- What each node reported for each key set (written by the distributor from the apply result).
CREATE TABLE node_credential_status (
    set_id uuid NOT NULL,
    node_id text NOT NULL,
    key_set text NOT NULL CHECK (key_set ~ '^[a-z][a-z0-9-]{0,62}$'),
    epoch bigint NOT NULL,
    generation bigint NOT NULL,
    result text NOT NULL CHECK (result IN ('ack', 'nack')),
    error_code text NULL CHECK (error_code IS NULL OR char_length(error_code) <= 64),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (node_id, key_set),
    FOREIGN KEY (node_id, set_id) REFERENCES node_identities (node_id, set_id) ON DELETE CASCADE,
    FOREIGN KEY (set_id, key_set) REFERENCES key_sets (set_id, id)
);

-- The second stream of the transactional outbox: one row per change, `NOTIFY gateway_control_credentials`.
CREATE TABLE credential_outbox (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    set_id uuid NOT NULL,
    key_set text NOT NULL,
    generation bigint NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    delivered_at timestamptz NULL,
    CONSTRAINT credential_outbox_set_generation UNIQUE (set_id, key_set, generation),
    FOREIGN KEY (set_id, key_set) REFERENCES key_sets (set_id, id)
);

-- Like the revision outbox, rows are marked delivered and never deleted.
CREATE TRIGGER credential_outbox_no_delete BEFORE DELETE ON credential_outbox
    FOR EACH ROW EXECUTE FUNCTION reject_outbox_delete();
CREATE TRIGGER credential_outbox_no_truncate BEFORE TRUNCATE ON credential_outbox
    FOR EACH STATEMENT EXECUTE FUNCTION reject_outbox_delete();

CREATE INDEX credential_outbox_undelivered ON credential_outbox (id) WHERE delivered_at IS NULL;

-- A node whose stream has no usable credential set for a key set the revision needs is held back.
ALTER TABLE node_status DROP CONSTRAINT node_status_held_reason_check;
ALTER TABLE node_status ADD CONSTRAINT node_status_held_reason_check
    CHECK (held_reason IS NULL OR held_reason IN ('secret_revoked', 'secret_provider_missing', 'secret_unavailable', 'tls_version', 'credentials_pending'));
