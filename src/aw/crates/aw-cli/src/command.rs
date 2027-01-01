//! One typed declaration defines the public command tree, options and help.

mod confirmation;
mod connection;
mod descriptor;
mod discovery;
mod dispatch;
mod instance;
mod inventory;
mod management;
mod package;
mod plan;
mod profile;
mod scope;
#[cfg(test)]
mod tests;
mod validation;

use clap::{Args, Parser, Subcommand};
use package::{Configure, Edit, Install, Show};

#[derive(Parser, Debug, PartialEq)]
#[command(
    name = "aw",
    version,
    about = "Run native Agents and manage local AW software and configuration",
    disable_help_subcommand = true,
    arg_required_else_help = true,
    after_help = "Install accepts local unpacked Provider bundles with package.json.\nUse aw connect and aw disconnect for native Hooks or cooperative SDK connections.\nOptions are command-local; --json is not a global output mode."
)]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand, Debug, PartialEq)]
enum Command {
    /// Launch a configured Agent; preserve its output, exit code and signals
    Run(Run),
    /// Connect native Hooks or a cooperative SDK application
    Connect(connection::Connect),
    /// Disconnect an idle native process or cooperative SDK application
    Disconnect(connection::Disconnect),
    /// Update a supported idle instance's runtime policy
    Update(Update),
    /// Run or query the local service; does not install a system service
    #[command(
        subcommand,
        after_help = "No system service is installed. serve runs in the foreground."
    )]
    Service(Service),
    /// Generate, inspect, validate or edit offline configuration
    #[command(subcommand)]
    Config(Config),
    /// Install a local Provider extension
    Install(Install),
    /// Remove selected packages or an entire installation, preserving unknown files
    Uninstall(package::Uninstall),
    /// List recorded installations or read public Provider capability declarations
    List(inventory::List),
    /// Check installed software files without repairing or starting anything
    Doctor(inventory::Query),
    /// Recover interrupted package operations from their durable local records
    Recover(management::Recover),
    /// Resolve declared Hook Sources and show their static coverage
    Plan(plan::Options),
    /// Query service and optional Provider views; may execute view commands
    Inspect(Inspect),
    /// Read one public audit page without connecting to the control socket
    AuditExport(AuditExport),
    /// Manage native startup assets or exchange application-owned instance JSON
    Instance(instance::Instance),
    /// Print a shell completion script; does not install it
    Completion {
        /// Shell receiving the generated script
        #[arg(value_enum)]
        shell: clap_complete::Shell,
    },
    /// List implemented public commands, not runtime or Provider capabilities
    #[command(hide = true)]
    Commands {
        /// Emit versioned metadata from the same declaration as parsing and help
        #[arg(long)]
        json: bool,
    },
    /// Send one operation from stdin JSON to an existing service
    #[command(hide = true)]
    Request(Request),
    /// Serve the command Provider stdin/stdout protocol
    #[command(hide = true)]
    Policy,
    /// Internal native callback protocol
    #[command(hide = true)]
    Hook(Hook),
    /// Internal reloadable native lifecycle protocol
    #[command(hide = true)]
    Bridge(Bridge),
    /// Internal resident SDK task lifecycle protocol
    #[command(hide = true)]
    Scope(Scope),
}

#[derive(Subcommand, Debug, PartialEq)]
enum Service {
    /// Run in the foreground without installing a system service
    Serve(Serve),
    /// Return the existing service's JSON status without starting it
    Status(Endpoint),
    /// Request graceful shutdown and retain the existing JSON response
    Stop(Endpoint),
}

#[derive(Subcommand, Debug, PartialEq)]
enum Config {
    /// Create an offline configuration with optional Provider templates
    Init(Box<Configure>),
    /// Check configuration; optionally compare a policy update's scope
    Validate(Validate),
    /// Print configuration JSON, including private Provider values
    Show(Show),
    /// Generate a custom instrumentation profile for one trusted tool function
    Profile(Box<profile::Options>),
    /// Compile SDK wiring hints without starting an Agent, service or Provider
    Descriptor(descriptor::Options),
    /// Show redacted native source declarations; does not load or activate them
    #[command(hide = true)]
    NativeSources(package::NativeSources),
    /// Record a native source reference without opening the native source
    #[command(hide = true)]
    AddNativeSource(package::AddNativeSource),
    /// Remove a reference while retaining the original native source
    #[command(hide = true)]
    RemoveNativeSource(package::RemoveNativeSource),
    /// Add a complete Provider definition without starting a service
    #[command(hide = true)]
    AddProvider(Edit),
    /// Remove an unreferenced Provider definition
    #[command(hide = true)]
    RemoveProvider(package::RemoveProvider),
    /// Add a complete event definition
    #[command(hide = true)]
    AddEvent(package::Event),
    /// Append a complete Hook step to an existing event
    #[command(hide = true)]
    AddHook(package::Event),
    /// Remove a Hook step; retain the event even when empty
    #[command(hide = true)]
    RemoveHook(package::RemoveHook),
}

#[derive(Args, Debug, PartialEq)]
struct Native {
    /// Configuration document; relative paths retain legacy behavior
    #[arg(long, value_name = "FILE")]
    config: String,
    /// Target name declared in the configuration
    #[arg(long, value_name = "TARGET")]
    agent: String,
    /// Generated target and Provider binding for an aw/v1alpha2 policy
    #[arg(long, value_name = "FILE")]
    binding: Option<String>,
    /// Native framework profile, not an AW deployment profile
    #[arg(long, value_name = "NAME")]
    native_profile: Option<String>,
}

#[derive(Args, Debug, PartialEq)]
struct Run {
    #[command(flatten)]
    native: Native,
    /// Opt in to the supported stable policy-update bridge
    #[arg(long)]
    reloadable: bool,
    /// Native framework settings file
    #[arg(long, value_name = "FILE")]
    native_settings: Option<String>,
    /// Native framework state directory
    #[arg(long, value_name = "DIR")]
    native_state_dir: Option<String>,
    /// Literal Agent arguments; use -- before the first argument
    #[arg(last = true, value_name = "AGENT_ARGS")]
    arguments: Vec<String>,
}

#[derive(Args, Debug, PartialEq)]
struct Endpoint {
    /// Original launch configuration (defaults to aw.yaml with --binding)
    #[arg(
        long,
        value_name = "FILE",
        required_unless_present_any = ["socket", "binding"],
        default_value_if("binding", clap::builder::ArgPredicate::IsPresent, "aw.yaml")
    )]
    config: Option<String>,
    /// Explicit local service socket
    #[arg(long, value_name = "ABS_PATH", conflicts_with_all = ["config", "binding"])]
    socket: Option<String>,
    /// Generated target and Provider binding for an aw/v1alpha2 policy
    #[arg(long, value_name = "FILE")]
    binding: Option<String>,
}

#[derive(Args, Debug, PartialEq)]
// The completion tree excludes the private flag and must not group it.
#[group(skip)]
struct Serve {
    /// Release the on-demand launcher's parent-death guard after binding.
    #[arg(long, hide = true)]
    detach_on_ready: bool,
    /// Configuration document
    #[arg(long, value_name = "FILE")]
    config: String,
    /// Absolute private service state directory
    #[arg(long, value_name = "ABS_DIR")]
    state_dir: String,
    /// Generated target and Provider binding for an aw/v1alpha2 policy
    #[arg(long, value_name = "FILE")]
    binding: Option<String>,
}

#[derive(Args, Debug, PartialEq)]
struct Validate {
    /// Candidate configuration document
    #[arg(long, value_name = "FILE")]
    config: String,
    /// Baseline for policy-only scope comparison; does not activate changes
    #[arg(long, value_name = "BASELINE_FILE")]
    against: Option<String>,
    /// Generated target and Provider binding for an aw/v1alpha2 policy
    #[arg(long, value_name = "FILE")]
    binding: Option<String>,
    #[command(flatten)]
    output: crate::output::Options,
}

#[derive(Args, Debug, PartialEq)]
#[command(group(clap::ArgGroup::new("selection").required(true).multiple(true).args(["agent", "instance", "pid"])))]
struct Update {
    /// Original launch configuration; defaults to aw.yaml without --socket
    #[arg(
        long,
        default_value = "aw.yaml",
        value_name = "FILE",
        conflicts_with = "socket"
    )]
    config: String,
    /// Explicit service socket; requires a separate --policy
    #[arg(long, value_name = "ABS_PATH", requires = "policy")]
    socket: Option<String>,
    /// Select a configured target or constrain --instance or --pid
    #[arg(long, value_name = "TARGET")]
    agent: Option<String>,
    /// Select an instance, optionally intersecting --agent
    #[arg(long, value_name = "ID")]
    instance: Option<String>,
    /// Select the root instance associated with this live local process
    #[arg(long, conflicts_with = "instance", value_name = "PID", value_parser = clap::value_parser!(u32).range(1..))]
    pid: Option<u32>,
    /// Separate candidate; defaults to --config for an existing connection
    #[arg(long, value_name = "FILE")]
    policy: Option<String>,
    /// Generated target and Provider binding for an aw/v1alpha2 policy
    #[arg(long, value_name = "FILE")]
    binding: Option<String>,
    /// Optimistic concurrency precondition; no automatic retry on conflict
    #[arg(long, value_name = "SHA256")]
    expected_revision: Option<String>,
}

#[derive(Args, Debug, PartialEq)]
struct Inspect {
    /// Absolute configuration file for service and Provider view queries
    #[arg(long, value_name = "ABS_FILE")]
    config: String,
    /// Generated target and Provider binding for an aw/v1alpha2 policy
    #[arg(long, value_name = "FILE")]
    binding: Option<String>,
    /// Required legacy JSON output; never a global option
    #[arg(long, required = true)]
    json: bool,
}

#[derive(Args, Debug, PartialEq)]
struct Request {
    /// Existing service socket; does not start a service
    #[arg(long, value_name = "ABS_PATH")]
    socket: String,
    /// RPC deadline in milliseconds (default: 5000)
    #[arg(long, value_name = "1..60000", value_parser = clap::value_parser!(u64).range(1..=60000))]
    timeout_ms: Option<u64>,
}

#[derive(Args, Debug, PartialEq)]
struct Bridge {
    #[arg(long)]
    adapter: String,
    #[arg(long, value_name = "FILE")]
    binding: String,
}

#[derive(Args, Debug, PartialEq)]
struct Hook {
    #[command(flatten)]
    bridge: Bridge,
    #[arg(long)]
    event: String,
    #[arg(long)]
    step: String,
    #[arg(long)]
    on_error: String,
    #[arg(long, value_parser = ["true"])]
    close_event: Option<String>,
    #[arg(long, hide = true, value_parser = ["true"])]
    event_receipt: Option<String>,
}

#[derive(Args, Debug, PartialEq)]
struct Scope {
    #[command(flatten)]
    bridge: Bridge,
    #[arg(long, value_parser = ["open", "acknowledge", "close", "invoke"])]
    action: String,
    #[arg(long)]
    event: Option<String>,
    #[arg(long)]
    step: Option<String>,
    #[arg(long)]
    on_error: Option<String>,
}

pub(crate) fn run(arguments: Vec<String>) -> crate::cli::Result<crate::cli::Exit> {
    if let Some(protocol) = arguments.first().filter(|name| {
        matches!(
            name.as_str(),
            "hook" | "bridge" | "scope" | "qoder-bootstrap" | "codex-hook"
        )
    }) {
        // Native callbacks have fail-closed replies and exit codes even for
        // malformed arguments. Keep their exact parser and protocol boundary.
        return crate::runtime(
            protocol,
            &crate::cli::Arguments::parse_protocol(arguments[1..].iter().cloned())?,
        );
    }
    let parsed = Cli::try_parse_from(std::iter::once("aw".to_owned()).chain(arguments.clone()));
    match parsed {
        Ok(cli) => dispatch::run(cli.command),
        Err(error) => {
            use clap::error::ErrorKind;
            match error.kind() {
                ErrorKind::DisplayHelp | ErrorKind::DisplayVersion => {
                    // Clap stops at a display flag. Do not silently discard later
                    // arguments, or allow duplicate display flags to hide errors.
                    let expected: &[&str] = if error.kind() == ErrorKind::DisplayVersion {
                        &["--version", "-V"]
                    } else {
                        &["--help", "-h"]
                    };
                    let queries = arguments
                        .iter()
                        .filter(|value| expected.contains(&value.as_str()))
                        .count();
                    if queries != 1
                        || !arguments
                            .last()
                            .is_some_and(|value| expected.contains(&value.as_str()))
                    {
                        return Err(
                            "help or version must be the final option and cannot be repeated"
                                .into(),
                        );
                    }
                    print!("{error}");
                    Ok(crate::cli::Exit::Code(0))
                }
                ErrorKind::DisplayHelpOnMissingArgumentOrSubcommand => {
                    print!("{error}");
                    Ok(crate::cli::Exit::Code(0))
                }
                _ => Err(error.into()),
            }
        }
    }
}

#[derive(Args, Debug, PartialEq)]
struct AuditExport {
    /// Existing private service state directory; reads its retained journal
    #[arg(long, value_name = "ABS_DIR")]
    state_dir: String,
    /// Bounded JSON request file; does not accept a control operation
    #[arg(long, value_name = "ABS_FILE")]
    request: String,
    /// Cooperative read deadline in milliseconds
    #[arg(long, default_value_t = 5000, value_parser = clap::value_parser!(u64).range(1..=60000))]
    timeout_ms: u64,
}
