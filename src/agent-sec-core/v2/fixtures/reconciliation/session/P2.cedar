@id("A-extra")
forbid (
    principal is SecCore::Cgroup,
    action == SecCore::Action::"file.read",
    resource is SecCore::File
)
when {
    principal has kubernetes &&
    principal.kubernetes.containerName == "agent" &&
    principal has sessionId &&
    principal.sessionId == "A" &&
    resource.path == "/workspaces/A/token.txt"
};
