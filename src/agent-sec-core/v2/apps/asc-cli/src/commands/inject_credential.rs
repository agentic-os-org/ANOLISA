//! One-step credential injection from a packaged built-in Cedar template.
//!
//! PAP derives Gateway assignments from the rendered Agent type and owner UID.
//! The packaged template supplies the HTTP grants and stays read-only.

use std::fs::File;
use std::io::{self, Read as _, Write};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use asc_credential_store::{
    Secret, generate_fake, lock_root_directory, read_root_asset, read_token_file, validate_pair,
    write_owner_file,
};
use asc_daemon_protocol::method::{
    GATEWAY_CA, GATEWAY_STATUS, POLICY_BINDINGS_LIST, POLICY_TEMPLATES_CREATE,
    POLICY_TEMPLATES_LIST,
};
use asc_daemon_protocol::{CreatePolicyParams, DaemonResponse, ListParams};
use asc_foundation_types::{ResourceId, Revision};
use asc_policy_types::authoring::PolicySource;
use asc_policy_types::cedar::CedarPolicySource;
use asc_policy_types::target::Failure;
use clap::{Args, ValueEnum};
use serde_json::{Value, json};

use super::common::encode;

/// Install-time location of packaged gateway policy templates.
const GATEWAY_DATADIR: &str = match option_env!("ASC_GATEWAY_DATADIR") {
    Some(path) => path,
    None => "/usr/share/anolisa/sec-core/gateway",
};
/// Root-only runtime area; the daemon reads staged files once at `policy create`.
const STAGING_ROOT: &str = "/run/agent-sec-core/inject-credential";
const POLICY_PREFIX: &str = "inject-credential";
const TEMPLATE_LIMIT: u64 = 256 * 1024;
const LIST_PAGE: u32 = 1000;

/// Packaged credential templates this command may instantiate.
#[derive(Debug, Clone, Copy, PartialEq, Eq, ValueEnum)]
pub(crate) enum Builtin {
    /// GitHub token injection (`github.cedar`).
    Github,
}

impl Builtin {
    const fn name(self) -> &'static str {
        match self {
            Self::Github => "github",
        }
    }
}

#[derive(Debug, Args)]
pub(crate) struct InjectCredentialCommand {
    /// Packaged credential template to instantiate.
    #[arg(long, value_enum)]
    builtin: Builtin,
    /// Private file holding the real token, owned by root or the Agent owner (0600).
    #[arg(long)]
    real_token_file: PathBuf,
    #[command(flatten)]
    owner: Owner,
    /// Agent type registered in the daemon's process mapping.
    #[arg(long)]
    agent_type: String,
    /// Existing fake token file to use instead of generating one.
    #[arg(long)]
    fake_token_file: Option<PathBuf>,
    /// Directory receiving the generated fake [default: ~OWNER/.config/agent-sec/gateway].
    #[arg(long, conflicts_with = "fake_token_file")]
    output_dir: Option<PathBuf>,
    /// Seconds to wait for this Policy revision to serve a ready Gateway Binding (0: no wait).
    #[arg(long, default_value_t = 0)]
    wait_seconds: u32,
    /// Validate the template and print the plan; read no token and contact no daemon.
    #[arg(long)]
    dry_run: bool,
}

#[derive(Debug, Args)]
#[group(required = true, multiple = false)]
struct Owner {
    /// Login name of the Agent process owner (not root).
    #[arg(long)]
    owner: Option<String>,
    /// UID of the Agent process owner (not 0).
    #[arg(long, value_parser = clap::value_parser!(u32).range(1..))]
    owner_uid: Option<u32>,
}

struct ResolvedOwner {
    uid: u32,
    gid: u32,
    home: Option<PathBuf>,
}

/// Removes the staged real/fake copies once the daemon has read them.
struct Staging {
    path: PathBuf,
    retain: bool,
}

impl Drop for Staging {
    fn drop(&mut self) {
        if !self.retain {
            let _ = std::fs::remove_dir_all(&self.path);
        }
    }
}

/// Inputs resolved before any token read or daemon request.
struct Plan {
    owner: ResolvedOwner,
    id: String,
    policy_name: String,
    staging: PathBuf,
    delivered: PathBuf,
    rendered: CedarPolicySource,
}

/// Daemon records created by one run.
struct Created {
    policy: Value,
    policy_id: ResourceId,
    revision: Revision,
    teardown: String,
}

impl InjectCredentialCommand {
    pub(crate) fn run(
        &self,
        socket: &Path,
        timeout: Duration,
        stdout: &mut impl Write,
        stderr: &mut impl Write,
    ) -> io::Result<u8> {
        if !cfg!(target_os = "linux") {
            return Err(failure("inject-credential requires Linux"));
        }
        let plan = self.plan()?;
        if self.dry_run {
            let preview = json!({
                "dryRun": true,
                "builtin": self.builtin.name(),
                "template": self.template_path(),
                "ownerUid": plan.owner.uid,
                "policyName": plan.policy_name,
                "agentType": self.agent_type,
                "fakeTokenFile": plan.delivered,
                "rules": rule_count(&plan.rendered),
            });
            return print_json(stdout, &preview);
        }
        if !rustix::process::geteuid().is_root() {
            return Err(failure("inject-credential must run as root"));
        }
        let real = read_private(&std::path::absolute(&self.real_token_file)?, plan.owner.uid)?;
        let fake = match &self.fake_token_file {
            Some(_) => read_private(&plan.delivered, plan.owner.uid)?
                .expose()
                .to_owned(),
            None => generate_fake(real.expose(), "auto").map_err(io::Error::other)?,
        };
        validate_pair(real.expose(), &fake).map_err(io::Error::other)?;
        let _lock = lock_root_directory(Path::new(STAGING_ROOT)).map_err(io::Error::other)?;
        self.reject_duplicate(socket, timeout, plan.owner.uid)?;
        let created = create(socket, timeout, &plan, &real, &fake)?;
        let (deployment, waited) = observe_deployment(
            socket,
            timeout,
            &created,
            Duration::from_secs(u64::from(self.wait_seconds)),
        );
        let result = self.report(socket, timeout, &plan, &created, &deployment);
        if self.fake_token_file.is_none() {
            deliver_fake(
                plan.delivered.parent().unwrap_or(Path::new("/")),
                &fake_name(self.builtin, &plan.id),
                &fake,
                &plan.owner,
                &created.teardown,
            )?;
        }
        print_json(stdout, &result)?;
        match waited {
            Ok(()) => Ok(0),
            Err(error) => {
                writeln!(stderr, "agent-sec-cli: {error}")?;
                Ok(1)
            }
        }
    }

    fn plan(&self) -> io::Result<Plan> {
        let owner = self.resolve_owner()?;
        let template = self.template()?;
        let id = random_id()?;
        let staging = Path::new(STAGING_ROOT).join(&id);
        let delivered = match &self.fake_token_file {
            Some(path) => std::path::absolute(path)?,
            None => self.output_dir(&owner)?.join(fake_name(self.builtin, &id)),
        };
        // Validates the template structure before any token or daemon access.
        let rendered = render(
            &template,
            &staging.join("real"),
            &staging.join("fake"),
            &self.agent_type,
            owner.uid,
        )?;
        let policy_name = format!("{}/{id}", self.policy_prefix(owner.uid));
        asc_policy_types::policy::validate_policy_name(&policy_name).map_err(failure)?;
        Ok(Plan {
            owner,
            id,
            policy_name,
            staging,
            delivered,
            rendered,
        })
    }

    /// Builds the result; gateway state is informational and never fails the run.
    fn report(
        &self,
        socket: &Path,
        timeout: Duration,
        plan: &Plan,
        created: &Created,
        deployment: &Deployment,
    ) -> Value {
        let status = &deployment.gateway;
        let enabled = status["enabled"].as_bool().unwrap_or(false);
        let ready = status["ready"].as_bool().unwrap_or(false);
        let ca = if ready {
            call(socket, timeout, GATEWAY_CA, &json!({}))
                .ok()
                .and_then(|value| value["caBundlePath"].as_str().map(str::to_owned))
        } else {
            None
        };
        let mut next = vec![format!(
            "start the Agent as UID {} with GH_TOKEN/GITHUB_TOKEN read from {}",
            plan.owner.uid,
            plan.delivered.display()
        )];
        if ca.is_some() {
            next.push(
                "point SSL_CERT_FILE/REQUESTS_CA_BUNDLE/GIT_SSL_CAINFO at caBundlePath".into(),
            );
        } else if !enabled {
            next.push(format!(
                "run `{} gateway enable` as root to start injection",
                cli(socket)
            ));
        }
        next.push(format!(
            "if withdrawn before first assignment, check pairIds in `{} gateway key list`; \
             retire a remaining pair only after confirming no other Policy or Scope references it",
            cli(socket)
        ));
        let pair_ids: std::collections::BTreeSet<&str> = created.policy["credentialBindings"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|item| item["pairId"].as_str())
            .collect();
        json!({
            "builtin": self.builtin.name(),
            "ownerUid": plan.owner.uid,
            "policyId": created.policy_id,
            "policyRevision": created.revision,
            "pairIds": pair_ids,
            "agentType": self.agent_type,
            "scopeId": deployment.bindings.as_ref().and_then(|rows| rows.first()).map(|row| &row["scopeId"]),
            "fakeTokenFile": plan.delivered,
            "gateway": {"enabled": enabled, "ready": ready, "caBundlePath": ca},
            "bindings": deployment.bindings,
            "next": next,
            "teardown": [&created.teardown],
        })
    }

    fn template_path(&self) -> PathBuf {
        Path::new(GATEWAY_DATADIR).join(format!("{}.cedar", self.builtin.name()))
    }

    fn template(&self) -> io::Result<CedarPolicySource> {
        let path = self.template_path();
        let bytes = read_root_asset(&path, TEMPLATE_LIMIT).map_err(io::Error::other)?;
        let text = String::from_utf8(bytes)
            .map_err(|_| failure(format!("{} is not valid UTF-8", path.display())))?;
        Ok(CedarPolicySource {
            schema: asc_policy_cedar::schema::embedded_reference(),
            text,
        })
    }

    fn resolve_owner(&self) -> io::Result<ResolvedOwner> {
        let user = match (&self.owner.owner, self.owner.owner_uid) {
            (Some(name), None) => Some(
                nix::unistd::User::from_name(name)
                    .map_err(io::Error::other)?
                    .ok_or_else(|| failure(format!("unknown owner {name:?}")))?,
            ),
            (None, Some(uid)) => nix::unistd::User::from_uid(nix::unistd::Uid::from_raw(uid))
                .map_err(io::Error::other)?,
            _ => unreachable!("clap requires exactly one owner; fields are private"),
        };
        let owner = if let Some(user) = user {
            ResolvedOwner {
                uid: user.uid.as_raw(),
                gid: user.gid.as_raw(),
                home: Some(user.dir),
            }
        } else {
            return Err(failure("the Agent owner UID must have a passwd entry"));
        };
        if owner.uid == 0 {
            return Err(failure("the Agent owner must not be root"));
        }
        Ok(owner)
    }

    fn output_dir(&self, owner: &ResolvedOwner) -> io::Result<PathBuf> {
        match (&self.output_dir, &owner.home) {
            (Some(directory), _) => std::path::absolute(directory),
            (None, Some(home)) => Ok(home.join(".config/agent-sec/gateway")),
            (None, None) => Err(failure(
                "the owner has no passwd entry; pass --output-dir or --fake-token-file",
            )),
        }
    }

    fn policy_prefix(&self, owner_uid: u32) -> String {
        format!(
            "{POLICY_PREFIX}/{}/{owner_uid}/{}",
            self.builtin.name(),
            self.agent_type
        )
    }

    /// A committed Policy reserves the target even before discovery publishes its first Scope.
    fn reject_duplicate(&self, socket: &Path, timeout: Duration, owner_uid: u32) -> io::Result<()> {
        let target = self.policy_prefix(owner_uid);
        let subject = asc_policy_cedar::deployment::SubjectSelector::Process {
            agent_type: self.agent_type.clone(),
            owner_uid: Some(owner_uid),
        };
        for policy in list_all(socket, timeout, POLICY_TEMPLATES_LIST)? {
            let existing = policy["policyName"]
                .as_str()
                .and_then(|name| name.rsplit_once('/'));
            if existing.is_none_or(|(prefix, _)| prefix != target) {
                continue;
            }
            let policy: asc_policy_types::policy::PreparedPolicy =
                serde_json::from_value(policy).map_err(io::Error::other)?;
            let PolicySource::Cedar(source) = &policy.template else {
                continue;
            };
            if policy.credential_bindings.is_empty() {
                continue;
            }
            let statements =
                asc_policy_cedar::deployment::statements(source).map_err(io::Error::other)?;
            if statements.iter().any(|statement| {
                statement.subject.as_ref().ok().and_then(Option::as_ref) == Some(&subject)
                    && policy
                        .credential_bindings
                        .iter()
                        .any(|binding| statement.credential_rule.as_ref() == Some(&binding.rule_id))
            }) {
                return Err(failure(format!(
                    "Policy {} already requests this credential for the same owner and Agent type; withdraw it first",
                    policy.policy_id
                )));
            }
        }
        Ok(())
    }
}

/// Registers the staged pair and submits the authored grants to PAP.
fn create(
    socket: &Path,
    timeout: Duration,
    plan: &Plan,
    real: &Secret,
    fake: &str,
) -> io::Result<Created> {
    let cli = cli(socket);
    let policy = {
        use std::os::unix::fs::OpenOptionsExt as _;
        let mut staging = Staging {
            path: plan.staging.clone(),
            retain: false,
        };
        write_owner_file(&staging.path, "real", real.expose(), 0, 0).map_err(io::Error::other)?;
        write_owner_file(&staging.path, "fake", fake, 0, 0).map_err(io::Error::other)?;
        let params = CreatePolicyParams {
            policy_name: plan.policy_name.clone(),
            template: PolicySource::Cedar(plan.rendered.clone()),
        };
        let recovery = staging.path.join("policy-source.json");
        let mut file = File::options()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&recovery)?;
        file.write_all(&serde_json::to_vec_pretty(&params.template).map_err(io::Error::other)?)?;
        file.sync_all()?;
        File::open(&staging.path)?.sync_all()?;
        call(socket, timeout, POLICY_TEMPLATES_CREATE, &params).map_err(|error| {
            // Registration may commit before Policy persistence, so preserve its exact source.
            staging.retain = true;
            failure(format!(
                "{error}; root-only recovery files retained in {}. Find Policy {:?} with \
                 `{cli} policy list`; if absent, after fixing the failure run \
                 `{cli} policy create --name {} --file {} --language json` to recover \
                 the same registration and its pair IDs. Check Gateway status after withdrawing \
                 the Policy before retiring unused pairs. Remove recovery files after cleanup",
                staging.path.display(),
                plan.policy_name,
                crate::sandbox::hook::shell_quote(&plan.policy_name),
                crate::sandbox::hook::shell_quote(&recovery.to_string_lossy())
            ))
        })?
    };
    let policy_id: ResourceId = field(&policy, "policyId")?;
    let revision: Revision = field(&policy, "revision")?;
    let delete_policy = format!(
        "{cli} policy delete --policy-id {policy_id} --revision {}",
        revision.get()
    );
    Ok(Created {
        teardown: delete_policy,
        policy,
        policy_id,
        revision,
    })
}

/// Permanently drops to the owner, then writes the generated fake as that owner.
///
/// Owner-writable parents can substitute directories between mkdir and open, so
/// root never writes there. A failure names the teardown of the admitted records.
fn deliver_fake(
    directory: &Path,
    name: &str,
    fake: &str,
    owner: &ResolvedOwner,
    teardown: &str,
) -> io::Result<()> {
    (|| {
        #[cfg(target_os = "linux")]
        nix::unistd::setgroups(&[]).map_err(io::Error::other)?;
        nix::unistd::setgid(nix::unistd::Gid::from_raw(owner.gid)).map_err(io::Error::other)?;
        nix::unistd::setuid(nix::unistd::Uid::from_raw(owner.uid)).map_err(io::Error::other)?;
        write_owner_file(directory, name, fake, owner.uid, owner.gid).map_err(io::Error::other)
    })()
    .map(drop)
    .map_err(|error| {
        failure(format!(
            "Policy was created but the fake file was not delivered: {error}; tear down with: {teardown}"
        ))
    })
}

/// Spells follow-up commands so they reach the same daemon as this run.
fn cli(socket: &Path) -> String {
    if socket == Path::new(crate::DEFAULT_SOCKET) {
        "agent-sec-cli".into()
    } else {
        format!(
            "agent-sec-cli --socket {}",
            crate::sandbox::hook::shell_quote(&socket.to_string_lossy())
        )
    }
}

/// Targets every packaged grant to one mapped Agent type and non-root UID.
fn render(
    template: &CedarPolicySource,
    real: &Path,
    fake: &Path,
    agent_type: &str,
    owner_uid: u32,
) -> io::Result<CedarPolicySource> {
    let (Some(real), Some(fake)) = (real.to_str(), fake.to_str()) else {
        return Err(failure("token file paths must be UTF-8"));
    };
    asc_policy_cedar::render_credential_grants(template, real, fake, agent_type, owner_uid)
        .map_err(io::Error::other)
}

fn rule_count(source: &CedarPolicySource) -> usize {
    asc_policy_cedar::http::compile(source).map_or(0, |rules| rules.len())
}

fn fake_name(builtin: Builtin, id: &str) -> String {
    format!("{}-{id}.fake", builtin.name())
}

/// Reads a token file owned by root or the Agent owner.
fn read_private(path: &Path, owner_uid: u32) -> io::Result<Secret> {
    use std::os::unix::fs::MetadataExt as _;
    let uid = std::fs::symlink_metadata(path)?.uid();
    if uid != 0 && uid != owner_uid {
        return Err(failure(format!(
            "{} must be owned by root or the Agent owner",
            path.display()
        )));
    }
    read_token_file(path, uid).map_err(io::Error::other)
}

fn random_id() -> io::Result<String> {
    let mut bytes = [0_u8; 16];
    File::open("/dev/urandom")?.read_exact(&mut bytes)?;
    Ok(bytes
        .iter()
        .fold(String::with_capacity(32), |mut text, byte| {
            let _ = std::fmt::Write::write_fmt(&mut text, format_args!("{byte:02x}"));
            text
        }))
}

fn call(
    socket: &Path,
    timeout: Duration,
    method: &str,
    params: &impl serde::Serialize,
) -> io::Result<Value> {
    let request = encode(method, params).map_err(io::Error::other)?;
    match asc_daemon_client::call(socket, &request, timeout).map_err(io::Error::other)? {
        DaemonResponse::Success(response) => Ok(response.result),
        DaemonResponse::Error(response) => Err(failure(format!(
            "{method} failed ({}): {}",
            response.error.code,
            response.error.message()
        ))),
    }
}

fn list_all(socket: &Path, timeout: Duration, method: &str) -> io::Result<Vec<Value>> {
    let mut items = Vec::new();
    loop {
        let offset = u32::try_from(items.len()).map_err(io::Error::other)?;
        let page = call(
            socket,
            timeout,
            method,
            &ListParams {
                limit: LIST_PAGE,
                offset,
            },
        )?;
        let batch: Vec<Value> = field(&page, "items")?;
        let total: u64 = field(&page, "total")?;
        let done = batch.is_empty();
        items.extend(batch);
        if done || u64::try_from(items.len()).unwrap_or(u64::MAX) >= total {
            return Ok(items);
        }
    }
}

#[derive(Default)]
struct Deployment {
    bindings: Option<Vec<Value>>,
    gateway: Value,
}

impl Deployment {
    fn binding_ready(&self, binding: &Value, created: &Created) -> bool {
        let scope = &binding["spec"]["scope"]["scopeId"];
        let id = &binding["spec"]["bindingId"];
        let route_ready = binding["status"]["deployments"]
            .as_array()
            .is_some_and(|routes| {
                routes.iter().any(|route| {
                    route["route"] == "gateway" && route["deploy"]["state"] == "SUCCEEDED"
                })
            });
        if binding["status"]["phase"] != "READY" || !route_ready {
            return false;
        }
        self.gateway["scopes"].as_array().is_some_and(|scopes| {
            scopes.iter().any(|domain| {
                let publication = &domain["automatic"];
                domain["scopeId"] == *scope
                    && publication["routedBindings"]
                        .as_array()
                        .is_some_and(|ids| ids.contains(id))
                    && publication["state"] == "serving"
                    && publication["canInject"] == true
                    && publication["policies"].as_array().is_some_and(|sources| {
                        sources.iter().any(|source| {
                            source["policyId"] == created.policy_id.as_str()
                                && source["policyRevision"] == created.revision.get()
                        })
                    })
            })
        })
    }

    fn check_bindings(&mut self, items: &[Value], created: &Created) -> io::Result<bool> {
        let mut views = Vec::new();
        let mut failed = false;
        let mut all_ready = true;
        for item in items {
            let spec = &item["spec"];
            let scope = &spec["scope"]["scopeId"];
            if spec["policy"]["policyId"] != created.policy_id.as_str()
                || spec["policy"]["revision"] != created.revision.get()
                || spec["policy"]["deployment"]["backend"] != "gateway"
            {
                continue;
            }
            let phase = &item["status"]["phase"];
            if matches!(
                phase.as_str(),
                Some("PENDING_DELETE" | "DELETING" | "DELETE_FAILED" | "DELETED")
            ) {
                continue;
            }
            let ready = self.binding_ready(item, created);
            all_ready &= ready;
            if phase == "APPLY_FAILED" {
                let error = serde_json::from_value::<Failure>(item["status"]["error"].clone());
                failed |= !error.is_ok_and(|error| error.is_recoverable());
            }
            views.push(json!({"bindingId": spec["bindingId"], "scopeId": scope,
                "pid": spec["scope"]["process"]["pid"], "phase": phase, "gatewayServing": ready}));
        }
        let ready = !views.is_empty() && all_ready;
        self.bindings = Some(views);
        if failed {
            return Err(failure("a Gateway Binding for this Policy revision failed"));
        }
        Ok(ready)
    }
}

fn observe_deployment(
    socket: &Path,
    timeout: Duration,
    created: &Created,
    wait: Duration,
) -> (Deployment, io::Result<()>) {
    let deadline = Instant::now() + wait;
    loop {
        let mut deployment = Deployment::default();
        let outcome = (|| {
            let status = call(socket, timeout, GATEWAY_STATUS, &json!({}));
            deployment.gateway = if wait.is_zero() {
                status.unwrap_or(Value::Null)
            } else {
                status?
            };
            if wait.is_zero() {
                return Ok(true);
            }
            let bindings = list_all(socket, timeout, POLICY_BINDINGS_LIST)?;
            deployment.check_bindings(&bindings, created)
        })();
        match outcome {
            Ok(true) => return (deployment, Ok(())),
            Err(error) => return (deployment, Err(error)),
            Ok(false) if Instant::now() >= deadline => {
                return (
                    deployment,
                    Err(failure(
                        "timed out waiting for this Policy revision's Gateway Bindings to be READY and serving",
                    )),
                );
            }
            Ok(false) => std::thread::sleep(Duration::from_millis(200)),
        }
    }
}

fn field<T: serde::de::DeserializeOwned>(value: &Value, name: &str) -> io::Result<T> {
    serde_json::from_value(value[name].clone())
        .map_err(|_| failure(format!("daemon result has no valid {name}")))
}

fn print_json(stdout: &mut impl Write, value: &Value) -> io::Result<u8> {
    let text = serde_json::to_string_pretty(value).map_err(io::Error::other)?;
    writeln!(stdout, "{text}")?;
    Ok(0)
}

fn failure(message: impl Into<String>) -> io::Error {
    io::Error::other(message.into())
}

#[cfg(test)]
#[path = "inject_credential_tests.rs"]
mod boundary_tests;

#[cfg(test)]
mod tests {
    use super::*;
    use clap::Parser;

    #[derive(Parser)]
    struct Arguments {
        #[command(flatten)]
        command: InjectCredentialCommand,
    }

    pub(super) fn parse(extra: &[&str]) -> Result<InjectCredentialCommand, clap::Error> {
        let mut argv = vec![
            "inject-credential",
            "--builtin",
            "github",
            "--real-token-file",
            "/root/real",
        ];
        argv.extend_from_slice(extra);
        Arguments::try_parse_from(argv).map(|arguments| arguments.command)
    }

    #[test]
    fn an_owner_and_an_agent_type_are_required() {
        let command = parse(&["--owner-uid", "1000", "--agent-type", "cosh"]).unwrap();
        assert_eq!(command.agent_type, "cosh");
        for extra in [
            &["--agent-type", "cosh"][..],
            &["--owner-uid", "1000"],
            &["--owner-uid", "0", "--agent-type", "cosh"],
            &[
                "--owner",
                "u",
                "--owner-uid",
                "1000",
                "--agent-type",
                "cosh",
            ],
            &["--owner-uid", "1000", "--executable", "/agent"],
            &[
                "--owner-uid",
                "1000",
                "--agent-type",
                "cosh",
                "--real-token-stdin",
            ],
            &[
                "--owner-uid",
                "1000",
                "--agent-type",
                "cosh",
                "--fake-token-file",
                "/f",
                "--output-dir",
                "/d",
            ],
        ] {
            assert!(parse(extra).is_err(), "{extra:?}");
        }
        let other = ["inject-credential", "--builtin", "gitlab"];
        assert!(Arguments::try_parse_from(other).is_err());
    }

    #[test]
    fn templates_resolve_only_inside_the_packaged_directory() {
        let command = parse(&["--owner-uid", "1000", "--agent-type", "cosh"]).unwrap();
        assert_eq!(
            command.template_path(),
            Path::new(GATEWAY_DATADIR).join("github.cedar")
        );
        assert_eq!(fake_name(Builtin::Github, "ab"), "github-ab.fake");
    }

    #[test]
    fn random_ids_are_unique_lowercase_hex() {
        let (first, second) = (random_id().unwrap(), random_id().unwrap());
        assert_ne!(first, second);
        assert_eq!(first.len(), 32);
        assert!(
            first
                .bytes()
                .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
        );
    }
}
