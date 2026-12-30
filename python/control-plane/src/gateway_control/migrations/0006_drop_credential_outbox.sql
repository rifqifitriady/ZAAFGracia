-- ZAAF Gracia control plane: the credential outbox is removed. Nothing ever read it: a change reaches a node through
-- `key_sets.generation`, the changelog (`credential_changes`) and `NOTIFY gateway_control_credentials`, so its rows
-- were never marked delivered and, with the no-delete triggers, only grew. Dropping the table drops its two
-- triggers, its unique constraint and the `credential_outbox_undelivered` index with it.
-- Never edit after release: the runner refuses a database whose recorded checksum differs from this file.

DROP TABLE credential_outbox;
