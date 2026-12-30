@id("A-read")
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
    (resource.path == "/workspaces" || resource.path like "/workspaces/*")
}
unless {
    resource.path == "/workspaces/A" || resource.path like "/workspaces/A/*"
};

@id("A-write")
forbid (
    principal is SecCore::Cgroup,
    action == SecCore::Action::"file.write",
    resource is SecCore::File
)
when {
    principal has kubernetes &&
    principal.kubernetes.containerName == "agent" &&
    principal has sessionId &&
    principal.sessionId == "A" &&
    [SecCore::WriteOperation::"write", SecCore::WriteOperation::"delete"]
        .contains(context.input.operation) &&
    (resource.path == "/workspaces" || resource.path like "/workspaces/*")
}
unless {
    resource.path == "/workspaces/A" || resource.path like "/workspaces/A/*"
};

@id("B-read")
forbid (
    principal is SecCore::Cgroup,
    action == SecCore::Action::"file.read",
    resource is SecCore::File
)
when {
    principal has kubernetes &&
    principal.kubernetes.containerName == "agent" &&
    principal has sessionId &&
    principal.sessionId == "B" &&
    (resource.path == "/workspaces" || resource.path like "/workspaces/*")
}
unless {
    resource.path == "/workspaces/B" || resource.path like "/workspaces/B/*"
};

@id("B-write")
forbid (
    principal is SecCore::Cgroup,
    action == SecCore::Action::"file.write",
    resource is SecCore::File
)
when {
    principal has kubernetes &&
    principal.kubernetes.containerName == "agent" &&
    principal has sessionId &&
    principal.sessionId == "B" &&
    [SecCore::WriteOperation::"write", SecCore::WriteOperation::"delete"]
        .contains(context.input.operation) &&
    (resource.path == "/workspaces" || resource.path like "/workspaces/*")
}
unless {
    resource.path == "/workspaces/B" || resource.path like "/workspaces/B/*"
};
