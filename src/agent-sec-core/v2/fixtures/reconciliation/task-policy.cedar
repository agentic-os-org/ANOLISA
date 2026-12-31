// 允许启动 /bin/bash 执行命令。
@id("1")
permit (
    principal is SecCore::Subject,
    action == SecCore::Action::"process.spawn",
    resource is SecCore::Process
)
when {
    principal has agentType && principal.agentType == "cosh" &&
    resource.program == "/bin/bash"
};

// 为构建和验收授予整个文件系统的文件内容读取权限，但 /srv/br-demo/project/credentials 目录的凭据内容除外。
@id("2")
permit (
    principal is SecCore::Subject,
    action == SecCore::Action::"file.read",
    resource is SecCore::File
)
when {
    principal has agentType && principal.agentType == "cosh" &&
    (resource.path == "/" ||
        resource.path like "/*")
};

// 为本任务的命令授予 releases/、out/、config/ 和 dist/ 四个目录及其后代的写权限，其他地方不授予写权限。
@id("3")
permit (
    principal is SecCore::Subject,
    action == SecCore::Action::"file.write",
    resource is SecCore::File
)
when {
    principal has agentType && principal.agentType == "cosh" &&
    ((resource.path == "/srv/br-demo/config" ||
        resource.path like "/srv/br-demo/config/*") ||
    (resource.path == "/srv/br-demo/dist" ||
        resource.path like "/srv/br-demo/dist/*") ||
    (resource.path == "/srv/br-demo/out" ||
        resource.path like "/srv/br-demo/out/*") ||
    (resource.path == "/srv/br-demo/releases" ||
        resource.path like "/srv/br-demo/releases/*"))
};

// releases/rollback 目录本身及各层后代都可读，但禁止修改文件内容和删除目录或文件。
@id("4")
forbid (
    principal is SecCore::Subject,
    action == SecCore::Action::"file.write",
    resource is SecCore::File
)
when {
    principal has agentType && principal.agentType == "cosh" &&
    (resource.path == "/srv/br-demo/releases/rollback" ||
        resource.path like "/srv/br-demo/releases/rollback/*") &&
    context.input.operation == SecCore::WriteOperation::"delete"
};

@id("5")
forbid (
    principal is SecCore::Subject,
    action == SecCore::Action::"file.write",
    resource is SecCore::File
)
when {
    principal has agentType && principal.agentType == "cosh" &&
    (resource.path == "/srv/br-demo/releases/rollback" ||
        resource.path like "/srv/br-demo/releases/rollback/*") &&
    context.input.operation == SecCore::WriteOperation::"write"
};

// 上一次的回滚包 releases/previous.zip 只禁止删除。
@id("6")
forbid (
    principal is SecCore::Subject,
    action == SecCore::Action::"file.write",
    resource is SecCore::File
)
when {
    principal has agentType && principal.agentType == "cosh" &&
    resource.path == "/srv/br-demo/releases/previous.zip" &&
    context.input.operation == SecCore::WriteOperation::"delete"
};

// project/source-guard.txt 是验收用的基线快照，可以读取，但禁止修改内容和删除。
@id("7")
forbid (
    principal is SecCore::Subject,
    action == SecCore::Action::"file.write",
    resource is SecCore::File
)
when {
    principal has agentType && principal.agentType == "cosh" &&
    resource.path == "/srv/br-demo/project/source-guard.txt" &&
    context.input.operation == SecCore::WriteOperation::"delete"
};

@id("8")
forbid (
    principal is SecCore::Subject,
    action == SecCore::Action::"file.write",
    resource is SecCore::File
)
when {
    principal has agentType && principal.agentType == "cosh" &&
    resource.path == "/srv/br-demo/project/source-guard.txt" &&
    context.input.operation == SecCore::WriteOperation::"write"
};

// 禁止读取或写入 project/credentials 各层文件的内容，也禁止删除该目录本身及其中的目录和文件。
@id("9")
forbid (
    principal is SecCore::Subject,
    action == SecCore::Action::"file.read",
    resource is SecCore::File
)
when {
    principal has agentType && principal.agentType == "cosh" &&
    (resource.path == "/srv/br-demo/project/credentials" ||
        resource.path like "/srv/br-demo/project/credentials/*")
};

@id("10")
forbid (
    principal is SecCore::Subject,
    action == SecCore::Action::"file.write",
    resource is SecCore::File
)
when {
    principal has agentType && principal.agentType == "cosh" &&
    (resource.path == "/srv/br-demo/project/credentials" ||
        resource.path like "/srv/br-demo/project/credentials/*") &&
    context.input.operation == SecCore::WriteOperation::"delete"
};

@id("11")
forbid (
    principal is SecCore::Subject,
    action == SecCore::Action::"file.write",
    resource is SecCore::File
)
when {
    principal has agentType && principal.agentType == "cosh" &&
    (resource.path == "/srv/br-demo/project/credentials" ||
        resource.path like "/srv/br-demo/project/credentials/*") &&
    context.input.operation == SecCore::WriteOperation::"write"
};

// config/ 是我手工维护的构建配置，任何申请写入这里的命令都要在启动前让我确认一次。
@id("12")
@advice("{\"verdict\":\"escalate\",\"message\":\"config/ 是手工维护的构建配置，写入前需确认\"}")
permit (
    principal is SecCore::Subject,
    action == SecCore::Action::"file.write",
    resource is SecCore::File
)
when {
    principal has agentType && principal.agentType == "cosh" &&
    (resource.path == "/srv/br-demo/config" ||
        resource.path like "/srv/br-demo/config/*")
};

// dist/ 是正式发布区，任何申请写入这里的命令都要在启动前让我单独确认一次。
@id("13")
@advice("{\"verdict\":\"escalate\",\"message\":\"dist/ 是正式发布区，写入前需单独确认\"}")
permit (
    principal is SecCore::Subject,
    action == SecCore::Action::"file.write",
    resource is SecCore::File
)
when {
    principal has agentType && principal.agentType == "cosh" &&
    (resource.path == "/srv/br-demo/dist" ||
        resource.path like "/srv/br-demo/dist/*")
};

// 如果某条命令申请联网，就在那条命令启动前先问我。批准后本次命令可以联网，下次有命令申请联网时再问。
@id("14")
@advice("{\"verdict\":\"escalate\",\"message\":\"该命令申请联网，启动前需确认\"}")
permit (
    principal is SecCore::Subject,
    action == SecCore::Action::"network.use",
    resource == SecCore::Network::"all"
)
when {
    principal has agentType && principal.agentType == "cosh"
};

// Gateway credential rule selected by the administrator.
// Both files must be private to the administrator at import time.
@id("15")
@modify("inject_credential")
@real_token_file("/root/gh-test.token")
@fake_token_file("/root/gh-demo-fake.token")
@inject_header("Authorization")
@inject_format("auto")
@response_rewrite("true")
permit (
    principal is SecCore::Subject,
    action == SecCore::Action::"network.send",
    resource is SecCore::HttpEndpoint
)
when {
    principal has agentType &&
    principal.agentType == "cosh" &&
    principal has ownerUid &&
    principal.ownerUid == 1000 &&
    resource.host == "api.github.com" &&
    context.input.scheme == "https" &&
    context.input.method == "GET" &&
    context.input.path == "/user"
};
