@modify("inject_credential")
@real_token_file("/root/FIXTURE_REAL_FILE")
@fake_token_file("/root/FIXTURE_FAKE_FILE")
@inject_header("Authorization")
@inject_format("auto")
@response_rewrite("true")
permit (
    principal is SecCore::Subject,
    action == SecCore::Action::"network.send",
    resource is SecCore::HttpEndpoint
)
when { principal has agentType && principal.agentType == "cosh" &&
       principal has ownerUid && principal.ownerUid == 1000 }
when { resource.host == "api.github.com" && context.input.scheme == "https" &&
       context.input.method == "GET" && context.input.path == "/user" };
