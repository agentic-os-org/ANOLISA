pub(super) fn failure_category(code: &str) -> &'static str {
    match code {
        "Cosh.OAuth.BrowserUnavailable" => "unavailable",
        "Cosh.OAuth.PortInUse" => "port",
        "Cosh.OAuth.SecretStoreUnavailable" => "secret_store",
        "Cosh.OAuth.StateUnavailable" => "state",
        "Cosh.OAuth.GenerationChanged" => "superseded",
        "Cosh.OAuth.Timeout" | "Cosh.OAuth.CallbackTimeout" => "timeout",
        "Sysom.Identity.SysomNotActivated" => "not_activated",
        "Sysom.Identity.PermissionDenied" => "permission",
        "Cosh.OAuth.AuthorizationDenied" => "denied",
        "Cosh.OAuth.Unavailable"
        | "Sysom.Identity.ProviderNotReady"
        | "Sysom.Identity.Throttled"
        | "Sysom.Identity.StsUnavailable"
        | "Sysom.Identity.StsInvalidResponse"
        | "Sysom.Identity.InternalError" => "service",
        _ => "failed",
    }
}

pub(super) fn safe_failure_code(code: &str) -> &'static str {
    [
        "Cosh.OAuth.BrowserUnavailable",
        "Cosh.OAuth.PortInUse",
        "Cosh.OAuth.SecretStoreUnavailable",
        "Cosh.OAuth.StateUnavailable",
        "Cosh.OAuth.GenerationChanged",
        "Cosh.OAuth.Timeout",
        "Cosh.OAuth.CallbackTimeout",
        "Sysom.Identity.SysomNotActivated",
        "Sysom.Identity.PermissionDenied",
        "Cosh.OAuth.AuthorizationDenied",
        "Cosh.OAuth.Unavailable",
        "Sysom.Identity.ProviderNotReady",
        "Sysom.Identity.Throttled",
        "Sysom.Identity.StsUnavailable",
        "Sysom.Identity.StsInvalidResponse",
        "Sysom.Identity.InternalError",
    ]
    .into_iter()
    .find(|known| *known == code)
    .unwrap_or("failed")
}

pub(super) fn failure_message(code: &str, zh: bool) -> &'static str {
    match (code, zh) {
        ("port", true) => "本机回调端口已被占用。请关闭占用程序后重新登录，或配置其他模型。原登录未改变。",
        ("port", false) => "Local callback port is busy. Close its owner before signing in again, or configure another model. The previous sign-in is unchanged.",
        ("secret_store", true) => "系统安全存储不可用，无法安全保存登录。请解锁或修复安全存储后重试；原登录未改变。",
        ("secret_store", false) => "System secret storage is unavailable. Unlock or repair it before retrying. The previous sign-in is unchanged.",
        ("superseded", true) => "登录已被其他操作取代。请取消并用 /auth 查看当前来源；本次未发送原问题。",
        ("superseded", false) => "Sign-in was superseded. Cancel and check the current source with /auth. The question was not sent.",
        ("timeout", true) => "登录已超时。可重新选择以创建新的授权任务，或取消；原登录未改变。",
        ("timeout", false) => "Sign-in timed out. Choose again to create a new authorization attempt, or cancel. The previous sign-in is unchanged.",
        ("not_activated", true) => "本次浏览器授权所用账号未完成服务开通或角色授权。请到操作系统控制台开通 SysOM，完成后重新登录；原登录未改变。",
        ("not_activated", false) => "Open OS Console to activate SysOM for the account used in this browser authorization, then sign in again. The previous sign-in is unchanged.",
        ("permission", true) => "本次浏览器授权所用账号缺少服务角色权限。请检查 SysOM 服务关联角色，修复后重新登录；原登录未改变。",
        ("permission", false) => "Check the SysOM service-linked role for the account used in this browser authorization, then sign in again. The previous sign-in is unchanged.",
        ("denied", true) => "本次浏览器授权被拒绝。可重新选择或取消；原登录未改变。",
        ("denied", false) => "Browser authorization was denied. Choose again or cancel. The previous sign-in is unchanged.",
        ("service", true) => "授权服务暂时不可用。请稍后重新登录或配置其他模型；原登录未改变。",
        ("service", false) => "Authorization service is temporarily unavailable. Try signing in later or configure another model. The previous sign-in is unchanged.",
        ("state", true) => "本机登录状态无法读写。请检查私有配置目录后重试；原问题未发送。",
        ("state", false) => "Local sign-in state could not be read or written. Check the private configuration directory before retrying. The question was not sent.",
        (_, true) => "未能完成本机授权，可重新选择或取消。原登录未改变。",
        (_, false) => "Local sign-in did not complete. Choose again or cancel. The previous sign-in is unchanged.",
    }
}
