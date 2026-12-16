-- ZAAF Gracia control plane C3: managed rollout (C3 spec §6).
-- Adds tables and columns; no C1 or C2 column changes meaning. Never edit after release: the runner
-- refuses a database whose recorded checksum differs from this file.

-- One rollout policy per deployment set. `version` is its ETag.
CREATE TABLE set_policies (
    set_id uuid PRIMARY KEY REFERENCES deployment_sets (id),
    canary_soak_seconds integer NOT NULL DEFAULT 300 CHECK (canary_soak_seconds BETWEEN 0 AND 86400),
    max_stale_seconds bigint NULL CHECK (max_stale_seconds IS NULL OR max_stale_seconds BETWEEN 1800 AND 31536000),
    version bigint NOT NULL DEFAULT 0 CHECK (version >= 0),
    updated_by text NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

INSERT INTO set_policies (set_id) SELECT id FROM deployment_sets;

-- C1 code creates sets unchanged: the policy row follows by trigger, as the epoch row does.
CREATE FUNCTION set_policies_create() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO set_policies (set_id) VALUES (NEW.id);
    RETURN NEW;
END
$$;

CREATE TRIGGER deployment_sets_policy AFTER INSERT ON deployment_sets
    FOR EACH ROW EXECUTE FUNCTION set_policies_create();
CREATE TRIGGER set_policies_no_delete BEFORE DELETE ON set_policies
    FOR EACH ROW EXECUTE FUNCTION reject_change();
CREATE TRIGGER set_policies_no_truncate BEFORE TRUNCATE ON set_policies
    FOR EACH STATEMENT EXECUTE FUNCTION reject_change();

-- A canary node receives a publish before the other nodes of its set.
ALTER TABLE node_identities ADD COLUMN canary boolean NOT NULL DEFAULT false;

-- Constant defaults: no existing row is rewritten, so the append-only trigger never fires.
ALTER TABLE revisions
    ADD COLUMN kind text NOT NULL DEFAULT 'publish' CHECK (kind IN ('publish', 'rollback')),
    ADD COLUMN rollback_of bigint NULL,
    ADD COLUMN max_stale_seconds bigint NULL
        CHECK (max_stale_seconds IS NULL OR max_stale_seconds BETWEEN 1800 AND 31536000),
    ADD CONSTRAINT revisions_rollback_of_kind CHECK ((kind = 'rollback') = (rollback_of IS NOT NULL)),
    ADD CONSTRAINT revisions_rollback_of_older CHECK (rollback_of < generation),
    ADD CONSTRAINT revisions_rollback_of_fk FOREIGN KEY (set_id, rollback_of) REFERENCES revisions (set_id, generation);

-- Exactly one rollout per revision, created in the publish or rollback transaction.
CREATE TABLE rollouts (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    set_id uuid NOT NULL REFERENCES deployment_sets (id),
    target_generation bigint NOT NULL,
    baseline_generation bigint NULL,
    mode text NOT NULL CHECK (mode IN ('canary', 'immediate')),
    state text NOT NULL CHECK (state IN ('canary', 'blocked', 'halted', 'promoted', 'superseded')),
    cohort text[] NOT NULL DEFAULT '{}',
    soak_seconds integer NOT NULL CHECK (soak_seconds BETWEEN 0 AND 86400),
    gate_since timestamptz NULL,
    version bigint NOT NULL DEFAULT 1 CHECK (version >= 1),
    halt_reason jsonb NULL
        CHECK (halt_reason IS NULL OR (jsonb_typeof(halt_reason) = 'array' AND jsonb_array_length(halt_reason) <= 200)),
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    promoted_by text NULL,
    promoted_at timestamptz NULL,
    halted_by text NULL,
    ended_at timestamptz NULL,
    CONSTRAINT rollouts_set_target UNIQUE (set_id, target_generation),
    CONSTRAINT rollouts_target_fk FOREIGN KEY (set_id, target_generation) REFERENCES revisions (set_id, generation),
    CONSTRAINT rollouts_baseline_fk FOREIGN KEY (set_id, baseline_generation) REFERENCES revisions (set_id, generation),
    CONSTRAINT rollouts_baseline_older CHECK (baseline_generation < target_generation),
    CONSTRAINT rollouts_cohort_mode CHECK ((mode = 'canary') = (cardinality(cohort) > 0)),
    -- An immediate rollout is promoted when it is created, and `promoted` is terminal.
    CONSTRAINT rollouts_immediate_promoted CHECK (mode = 'canary' OR state = 'promoted')
);

-- At most one open rollout per set.
CREATE UNIQUE INDEX rollouts_one_open ON rollouts (set_id) WHERE state IN ('canary', 'blocked', 'halted');

-- Creation and the legal transitions (C3 spec §4.3). A state change moves `version` (the ETag) by
-- exactly one; any other update (`gate_since`) leaves it.
CREATE FUNCTION rollouts_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.version <> 1 OR (NEW.mode = 'canary' AND NEW.state <> 'canary') THEN
            RAISE EXCEPTION USING ERRCODE = 'check_violation',
                MESSAGE = 'a rollout starts at version 1, in state canary or (immediate) promoted';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.id IS DISTINCT FROM OLD.id OR NEW.set_id IS DISTINCT FROM OLD.set_id
        OR NEW.target_generation IS DISTINCT FROM OLD.target_generation
        OR NEW.baseline_generation IS DISTINCT FROM OLD.baseline_generation
        OR NEW.mode IS DISTINCT FROM OLD.mode OR NEW.cohort IS DISTINCT FROM OLD.cohort
        OR NEW.soak_seconds IS DISTINCT FROM OLD.soak_seconds
        OR NEW.created_by IS DISTINCT FROM OLD.created_by OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation', MESSAGE = 'a rollout''s identity and plan are immutable';
    END IF;
    IF NEW.state IS DISTINCT FROM OLD.state THEN
        IF NOT ((OLD.state = 'canary' AND NEW.state IN ('blocked', 'halted', 'promoted', 'superseded'))
                OR (OLD.state = 'blocked' AND NEW.state IN ('canary', 'halted', 'promoted', 'superseded'))
                OR (OLD.state = 'halted' AND NEW.state IN ('promoted', 'superseded'))) THEN
            RAISE EXCEPTION USING ERRCODE = 'check_violation',
                MESSAGE = 'illegal rollout transition ' || OLD.state || ' -> ' || NEW.state;
        END IF;
        IF NEW.version <> OLD.version + 1 THEN
            RAISE EXCEPTION USING ERRCODE = 'check_violation', MESSAGE = 'a rollout state change moves version by one';
        END IF;
    ELSIF NEW.version <> OLD.version THEN
        RAISE EXCEPTION USING ERRCODE = 'check_violation', MESSAGE = 'rollouts.version moves only with the state';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER rollouts_guard BEFORE INSERT OR UPDATE ON rollouts
    FOR EACH ROW EXECUTE FUNCTION rollouts_guard();
CREATE TRIGGER rollouts_no_delete BEFORE DELETE ON rollouts
    FOR EACH ROW EXECUTE FUNCTION reject_change();
CREATE TRIGGER rollouts_no_truncate BEFORE TRUNCATE ON rollouts
    FOR EACH STATEMENT EXECUTE FUNCTION reject_change();

-- Every set published before C3 gets one promoted rollout of its newest revision.
INSERT INTO rollouts (set_id, target_generation, baseline_generation, mode, state, soak_seconds, created_by,
                      promoted_by, promoted_at, ended_at)
SELECT set_id, max(generation), NULL, 'immediate', 'promoted', 300, 'system:migration', 'system:migration', now(), now()
FROM revisions GROUP BY set_id;
