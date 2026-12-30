-- ZAAF Gracia control plane: client certificate key sets (E2 spec 8.3 and 5.2). A key set may now be of
-- kind `client_cert`: its credentials match a certificate by a URI name, a DNS name or a public key hash, so
-- they have no secret half and no verifier key, and they live in a table of their own. A revocation can also
-- name a certificate or key hash that was never registered. It adds two tables. On tables that exist it changes
-- exactly this: `key_sets` accepts the kind `client_cert` (its kind check is widened, the kind can no longer
-- change, and a unique constraint on id and kind is added); `credentials` and `verifier_keys` refuse a row of a
-- key set that is not of kind `api_key` (a trigger on insert); `credential_changes` accepts three more operations
-- and a reference of up to 128 characters (two checks widened). No row, column or other rule of those tables moves.
-- Never edit after release: the runner refuses a database whose recorded checksum differs from this file.

ALTER TABLE key_sets DROP CONSTRAINT key_sets_kind_check;
ALTER TABLE key_sets ADD CONSTRAINT key_sets_kind_check CHECK (kind IN ('api_key', 'client_cert'));

-- The kind is what the rows of the other tables are checked against, so it is final.
CREATE FUNCTION key_sets_kind_final() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.kind IS DISTINCT FROM OLD.kind THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation', MESSAGE = 'key_sets: the kind of a key set never changes';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER key_sets_kind_final BEFORE UPDATE ON key_sets
    FOR EACH ROW EXECUTE FUNCTION key_sets_kind_final();

-- A composite foreign key on (set_id, id, kind) ties the rows of the certificate tables to a key set of their kind.
ALTER TABLE key_sets ADD CONSTRAINT key_sets_with_kind UNIQUE (set_id, id, kind);

-- The two tables of migration 0005 that only an API key set may use. They cannot carry the foreign key above (they
-- have no kind column and 0005 is not edited), so a trigger reads the kind of the key set they join (a key set that does not exist is the foreign key's to refuse).
CREATE FUNCTION require_api_key_set() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM key_sets WHERE set_id = NEW.set_id AND id = NEW.key_set AND kind <> 'api_key') THEN
        RAISE EXCEPTION USING ERRCODE = 'check_violation', MESSAGE = TG_TABLE_NAME || ': only a key set of kind api_key has these rows';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER credentials_require_api_key_set BEFORE INSERT ON credentials
    FOR EACH ROW EXECUTE FUNCTION require_api_key_set();
CREATE TRIGGER verifier_keys_require_api_key_set BEFORE INSERT ON verifier_keys
    FOR EACH ROW EXECUTE FUNCTION require_api_key_set();

-- The changelog gains the operations of a certificate set. A revocation of a hash nobody registered is named
-- `cert:` or `spki:` followed by 64 hex characters (70 at most), so the reference may be longer than before.
ALTER TABLE credential_changes DROP CONSTRAINT credential_changes_op_check;
ALTER TABLE credential_changes ADD CONSTRAINT credential_changes_op_check CHECK (op IN (
    'upsert_credential', 'remove_credential', 'revoke', 'upsert_consumer', 'remove_consumer', 'vk_add', 'vk_retire',
    'upsert_cert_credential', 'remove_cert_credential', 'cert_revoke'));
ALTER TABLE credential_changes DROP CONSTRAINT credential_changes_ref_check;
ALTER TABLE credential_changes ADD CONSTRAINT credential_changes_ref_check CHECK (char_length(ref) BETWEEN 1 AND 128);

-- One row per registered certificate match: what the certificate presents (a URI name, a DNS name or the hash of
-- its public key) and the consumer it stands for. The value follows the grammar the node applies (a URI of at
-- most 512 visible ASCII characters with a scheme, a lower-case DNS name without a wildcard, 64 lower-case hex
-- characters). Only a shortened expiry, the revocation and the replacement mark may change. The id is 10 random
-- bytes, written as 16 base32 characters in the API and the changelog, like the lookup id of an API key.
CREATE TABLE cert_credentials (
    set_id uuid NOT NULL,
    key_set text NOT NULL,
    set_kind text NOT NULL DEFAULT 'client_cert' CHECK (set_kind = 'client_cert'),
    id bytea NOT NULL CHECK (octet_length(id) = 10),
    consumer text NOT NULL,
    match_kind text NOT NULL CHECK (match_kind IN ('san_uri', 'san_dns', 'spki_sha256')),
    match_value text NOT NULL,
    description text NULL CHECK (description IS NULL OR char_length(description) <= 256),
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz NULL,
    revoked_by text NULL,
    replaced_by bytea NULL CHECK (replaced_by IS NULL OR octet_length(replaced_by) = 10),
    CHECK ((revoked_at IS NULL) = (revoked_by IS NULL)),
    CHECK (CASE match_kind
        WHEN 'san_uri' THEN octet_length(match_value) <= 512 AND match_value ~ '^[A-Za-z][A-Za-z0-9+.-]*:[!-~]+$'
        WHEN 'san_dns' THEN octet_length(match_value) <= 253
            AND match_value ~ '^[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?(\.[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?)*$'
        ELSE match_value ~ '^[0-9a-f]{64}$'
    END),
    PRIMARY KEY (set_id, id),
    FOREIGN KEY (set_id, key_set, set_kind) REFERENCES key_sets (set_id, id, kind),
    FOREIGN KEY (set_id, key_set, consumer) REFERENCES consumers (set_id, key_set, id)
);

CREATE INDEX cert_credentials_by_consumer ON cert_credentials (set_id, key_set, consumer);

CREATE FUNCTION cert_credentials_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.set_id, NEW.key_set, NEW.id, NEW.consumer, NEW.match_kind, NEW.match_value, NEW.description,
        NEW.created_by, NEW.created_at)
       IS DISTINCT FROM
       (OLD.set_id, OLD.key_set, OLD.id, OLD.consumer, OLD.match_kind, OLD.match_value, OLD.description,
        OLD.created_by, OLD.created_at) THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation',
            MESSAGE = 'cert_credentials: only expires_at, the revocation and replaced_by may change';
    END IF;
    IF NEW.expires_at > OLD.expires_at THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation', MESSAGE = 'cert_credentials: an expiry can only be shortened';
    END IF;
    IF OLD.revoked_at IS NOT NULL
       AND (NEW.revoked_at, NEW.revoked_by, NEW.expires_at) IS DISTINCT FROM (OLD.revoked_at, OLD.revoked_by, OLD.expires_at) THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation', MESSAGE = 'cert_credentials: a revocation is final';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER cert_credentials_immutable BEFORE UPDATE ON cert_credentials
    FOR EACH ROW EXECUTE FUNCTION cert_credentials_immutable();
CREATE TRIGGER cert_credentials_no_delete BEFORE DELETE ON cert_credentials
    FOR EACH ROW EXECUTE FUNCTION reject_change();
CREATE TRIGGER cert_credentials_no_truncate BEFORE TRUNCATE ON cert_credentials
    FOR EACH STATEMENT EXECUTE FUNCTION reject_change();

-- A certificate or key hash that was revoked without ever being registered (a leaf that leaked, or the key of
-- one), so the deny list does not depend on a row that was never made. `until` is when the revocation stops
-- mattering: for a certificate its `notAfter` or later; for a key hash, the time after which no certificate of
-- that key can still be accepted, which the operator chooses. It can only be made longer.
CREATE TABLE cert_revocations (
    set_id uuid NOT NULL,
    key_set text NOT NULL,
    set_kind text NOT NULL DEFAULT 'client_cert' CHECK (set_kind = 'client_cert'),
    kind text NOT NULL CHECK (kind IN ('cert_sha256', 'spki_sha256')),
    value text NOT NULL CHECK (value ~ '^[0-9a-f]{64}$'),
    until timestamptz NOT NULL,
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (set_id, key_set, kind, value),
    FOREIGN KEY (set_id, key_set, set_kind) REFERENCES key_sets (set_id, id, kind)
);

CREATE FUNCTION cert_revocations_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.set_id, NEW.key_set, NEW.kind, NEW.value, NEW.created_by, NEW.created_at)
       IS DISTINCT FROM (OLD.set_id, OLD.key_set, OLD.kind, OLD.value, OLD.created_by, OLD.created_at) THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation', MESSAGE = 'cert_revocations: only until may change';
    END IF;
    IF NEW.until < OLD.until THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation', MESSAGE = 'cert_revocations: a revocation can only last longer';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER cert_revocations_immutable BEFORE UPDATE ON cert_revocations
    FOR EACH ROW EXECUTE FUNCTION cert_revocations_immutable();
CREATE TRIGGER cert_revocations_no_delete BEFORE DELETE ON cert_revocations
    FOR EACH ROW EXECUTE FUNCTION reject_change();
CREATE TRIGGER cert_revocations_no_truncate BEFORE TRUNCATE ON cert_revocations
    FOR EACH STATEMENT EXECUTE FUNCTION reject_change();

-- Entries not yet expired (revoked ones included: a revoked entry keeps its slot until its expiry) and
-- revocations not yet lapsed may not pass 10,000 per key set together, so the message a node receives stays
-- within the bounds of spec 5.2. The key set row is locked first, as the credential cap does, so two concurrent
-- inserts are counted one after the other. A consumer holds at most 10 active entries.
CREATE FUNCTION cert_set_cap() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM key_sets WHERE set_id = NEW.set_id AND id = NEW.key_set FOR NO KEY UPDATE;
    IF (SELECT count(*) FROM cert_credentials WHERE set_id = NEW.set_id AND key_set = NEW.key_set AND expires_at > now())
     + (SELECT count(*) FROM cert_revocations WHERE set_id = NEW.set_id AND key_set = NEW.key_set AND until > now()) >= 10000 THEN
        RAISE EXCEPTION USING ERRCODE = 'check_violation', MESSAGE = 'credential_set_full';
    END IF;
    IF TG_TABLE_NAME = 'cert_credentials' THEN
        IF NEW.revoked_at IS NULL AND NEW.expires_at > now() AND (SELECT count(*) FROM cert_credentials
            WHERE set_id = NEW.set_id AND key_set = NEW.key_set AND consumer = NEW.consumer
              AND revoked_at IS NULL AND expires_at > now()) >= 10 THEN
            RAISE EXCEPTION USING ERRCODE = 'check_violation', MESSAGE = 'credential_limit';
        END IF;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER cert_credentials_cap BEFORE INSERT ON cert_credentials
    FOR EACH ROW EXECUTE FUNCTION cert_set_cap();
CREATE TRIGGER cert_revocations_cap BEFORE INSERT ON cert_revocations
    FOR EACH ROW EXECUTE FUNCTION cert_set_cap();

-- A revocation that has lapsed keeps its row, and extending it brings it back into the count: the same check runs
-- when an update takes `until` from the past to the future. (Nothing else can bring a counted row back: an entry's
-- expiry can only be shortened and a revocation of an entry is final.)
CREATE TRIGGER cert_revocations_cap_revived BEFORE UPDATE OF until ON cert_revocations
    FOR EACH ROW WHEN (OLD.until <= now() AND NEW.until > now()) EXECUTE FUNCTION cert_set_cap();
