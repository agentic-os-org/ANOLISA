@id("baseline")
forbid (
    principal is SecCore::Cgroup,
    action == SecCore::Action::"file.read",
    resource is SecCore::File
)
when {
    principal has kubernetes &&
    principal.kubernetes.containerName == "agent" &&
    resource.path == "/etc/shadow"
};
