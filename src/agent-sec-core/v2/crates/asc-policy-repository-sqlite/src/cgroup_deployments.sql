CREATE INDEX bindings_by_cgroup ON bindings(container_identity,session_id,binding_id)
    WHERE container_identity IS NOT NULL;
CREATE TABLE cgroup_deployments (
    container_identity TEXT NOT NULL CHECK(json_valid(container_identity)),
    session_id TEXT NOT NULL,
    deployment_json TEXT NOT NULL CHECK(json_valid(deployment_json)),
    PRIMARY KEY (container_identity,session_id)
) STRICT;
