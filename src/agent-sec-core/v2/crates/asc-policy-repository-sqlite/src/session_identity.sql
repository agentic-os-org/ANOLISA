ALTER TABLE bindings RENAME TO v4_bindings;
DROP INDEX bindings_by_scope;
CREATE TABLE bindings (
    binding_id TEXT COLLATE BINARY PRIMARY KEY NOT NULL,
    scope_id TEXT COLLATE BINARY NOT NULL REFERENCES scopes(scope_id) ON DELETE RESTRICT,
    policy_id TEXT COLLATE BINARY NOT NULL,
    boot_id TEXT NOT NULL,
    pid_namespace TEXT,
    pid INTEGER CHECK (pid BETWEEN 1 AND 4294967295),
    start_time TEXT CHECK (length(start_time) BETWEEN 1 AND 20  AND start_time NOT GLOB '*[^0-9]*' AND substr(start_time, 1, 1) BETWEEN '1' AND '9'),
    binding_revision INTEGER NOT NULL CHECK (binding_revision BETWEEN 1 AND 4294967295),
    spec_json TEXT NOT NULL CHECK (json_valid(spec_json)),
    phase TEXT NOT NULL CHECK (phase IN ('PENDING_APPLY', 'APPLYING', 'READY', 'APPLY_FAILED',  'PENDING_DELETE', 'DELETING', 'DELETE_FAILED')),
    error_json TEXT CHECK (error_json IS NULL OR json_valid(error_json)),
    status_version INTEGER NOT NULL CHECK (status_version >= 1),
    deployments_json TEXT NOT NULL CHECK (json_valid(deployments_json)),
    last_write_id TEXT,
    last_write_digest BLOB,
    last_write_result_json TEXT CHECK (last_write_result_json IS NULL OR json_valid(last_write_result_json)),
    container_identity TEXT CHECK(container_identity IS NULL OR json_valid(container_identity)),
    session_id TEXT CHECK(session_id IS NULL OR (container_identity IS NOT NULL AND length(trim(session_id)) > 0)),
    CHECK ((container_identity IS NULL AND pid IS NOT NULL AND start_time IS NOT NULL AND pid_namespace IS NOT NULL)
        OR (container_identity IS NOT NULL AND pid IS NULL AND start_time IS NULL AND pid_namespace IS NULL)),
    CHECK ((last_write_id IS NULL AND last_write_digest IS NULL AND last_write_result_json IS NULL)
        OR (last_write_id IS NOT NULL AND last_write_digest IS NOT NULL AND length(last_write_digest)=32 AND last_write_result_json IS NOT NULL)),
    UNIQUE(scope_id,policy_id,boot_id,pid_namespace,pid,start_time)
) STRICT;
INSERT INTO bindings(
    binding_id,scope_id,policy_id,boot_id,pid_namespace,pid,start_time,binding_revision,spec_json,phase,error_json,status_version,deployments_json,last_write_id,last_write_digest,last_write_result_json,container_identity
) SELECT binding_id,scope_id,policy_id,boot_id,pid_namespace,pid,start_time,binding_revision,spec_json,phase,error_json,status_version,deployments_json,last_write_id,last_write_digest,last_write_result_json,container_identity FROM v4_bindings;
DROP TABLE v4_bindings;
CREATE INDEX bindings_by_scope ON bindings(scope_id,binding_id);
CREATE UNIQUE INDEX binding_cgroup_target
    ON bindings(scope_id,policy_id,container_identity,COALESCE(session_id,''))
    WHERE container_identity IS NOT NULL;
