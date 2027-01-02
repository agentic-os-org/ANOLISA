//! Package management backend — routes operations to dnf/apt/zypper.

use std::collections::HashSet;
use std::process::{Command, Output};

use cosh_types::error::{CoshError, ErrorCode};
use cosh_types::pkg::*;
use regex::Regex;

use crate::detect::{Distro, PkgManager};
use crate::validate::validate_pkg_name;
use crate::{run_command, PKG_TIMEOUT};

/// Execute a package install operation on the detected distro.
///
/// When `dry_run` is true, the package manager's simulation mode is used to
/// check that dependency resolution succeeds against the current metadata
/// without changing the installed package set: dnf resolves the transaction and
/// declines it (`--assumeno`), apt-get and zypper use their native `--dry-run`,
/// and Brew (which has no simulation mode) falls back to `brew info`.
///
/// A dry-run never downloads packages and never writes to the rpm/dpkg
/// database. Two consequences follow. It is not free of I/O: dnf and zypper
/// read repository metadata and fetch it over the network when the local copy
/// is missing or expired. And success is not a promise that the real
/// transaction applies — download, signature, file-conflict, scriptlet, and
/// concurrent-state failures all occur after the point where the simulation
/// stops.
pub fn pkg_install(
    distro: &Distro,
    package: &str,
    dry_run: bool,
) -> Result<PkgInstallResult, CoshError> {
    validate_pkg_name(package)?;
    let mgr = distro.pkg_manager();
    if mgr == PkgManager::Apt {
        require_literal_apt_name(package)?;
    }

    // Brew has no native dry-run flag; validate existence via `brew info`.
    if dry_run && mgr == PkgManager::Brew {
        let output = run_command(
            Command::new("brew").args(["info", package]),
            PKG_TIMEOUT,
            "pkg",
        )?;
        if !output.status.success() {
            return Err(CoshError::new(
                ErrorCode::PkgNotFound,
                format!("package '{}' not found in any enabled repository", package),
                "pkg",
            )
            .with_hint(pkg_search_hint(package)));
        }
        return Ok(PkgInstallResult {
            package: package.to_string(),
            version: "(dry-run)".to_string(),
            already_installed: false,
            dependencies_installed: vec![],
        });
    }

    let (cmd, args) = match mgr {
        PkgManager::Dnf => ("dnf", build_dnf_install_args(package, dry_run)),
        PkgManager::Apt => ("apt-get", build_apt_install_args(package, dry_run)),
        PkgManager::Zypper => ("zypper", build_zypper_install_args(package, dry_run)),
        PkgManager::Brew => ("brew", vec!["install", package]),
        PkgManager::Unknown => {
            return Err(CoshError::new(
                ErrorCode::UnsupportedDistro,
                format!("No package manager detected for {}", distro),
                "pkg",
            )
            .with_hint("Specify --pkg-backend to override detection"));
        }
    };

    let output = run_command(&mut pkg_command(cmd, &args, dry_run), PKG_TIMEOUT, "pkg")?;

    if output.status.success() || is_zypper_exit(mgr, &output, &[106]) {
        let stdout = String::from_utf8_lossy(&output.stdout);
        // apt/dnf return exit 0 even when package is already installed
        let already = is_already_installed(&stdout);
        Ok(PkgInstallResult {
            package: package.to_string(),
            version: if dry_run {
                "(dry-run)".to_string()
            } else {
                parse_installed_version(package, mgr)
            },
            already_installed: already,
            dependencies_installed: vec![],
        })
    } else {
        let stderr = String::from_utf8_lossy(&output.stderr);
        let stdout = String::from_utf8_lossy(&output.stdout);
        if is_pkg_not_found(&stderr, &stdout, mgr) {
            Err(CoshError::new(
                ErrorCode::PkgNotFound,
                format!("package '{}' not found in any enabled repository", package),
                "pkg",
            )
            .with_hint(pkg_search_hint(package)))
        } else if dry_run && mgr == PkgManager::Dnf && is_dnf_dry_run_abort(&stderr, &stdout) {
            // dnf exits 1 once it declines the resolved transaction, so the
            // simulation succeeded: the package is installable.
            Ok(PkgInstallResult {
                package: package.to_string(),
                version: "(dry-run)".to_string(),
                already_installed: false,
                dependencies_installed: vec![],
            })
        } else if stderr.contains("already installed")
            || stderr.contains("is already the newest")
            || stdout.contains("already installed")
            || stdout.contains("is already the newest")
        {
            Ok(PkgInstallResult {
                package: package.to_string(),
                version: String::new(),
                already_installed: true,
                dependencies_installed: vec![],
            })
        } else {
            Err(CoshError::new(
                ErrorCode::PkgBackendError,
                format!("{} install failed: {}", cmd, stderr.trim()),
                "pkg",
            )
            .recoverable(true)
            .with_hint(pkg_search_hint(package)))
        }
    }
}

/// Search for packages using the detected backend.
///
/// apt and dnf keep only packages whose whole name matches the glob, so a
/// plain term returns exactly that package on both backends. For a plain term,
/// `dnf search` itself also matches substrings in package names and summaries;
/// those results are discarded. Use `bash*` for a prefix or `*bash*` for a
/// substring.
///
/// The query is passed as one argument without shell expansion. CLI callers use
/// [`crate::validate::validate_pkg_search_query`] to enforce a portable pattern
/// subset; direct callers are responsible for choosing their validation policy.
pub fn pkg_search(distro: &Distro, query: &str) -> Result<PkgSearchResult, CoshError> {
    let mgr = distro.pkg_manager();
    let apt_query = glob_to_apt_regex(query);
    let name_matcher = whole_name_matcher(mgr, query)?;
    let (cmd, args) = match mgr {
        PkgManager::Dnf => ("dnf", vec!["search", "-q", query]),
        PkgManager::Apt => ("apt-cache", vec!["search", "--names-only", &apt_query]),
        PkgManager::Zypper => ("zypper", vec!["search", query]),
        PkgManager::Brew => ("brew", vec!["search", query]),
        PkgManager::Unknown => {
            return Err(CoshError::new(
                ErrorCode::UnsupportedDistro,
                format!("No package manager detected for {}", distro),
                "pkg",
            ));
        }
    };

    let output = run_command(Command::new(cmd).args(&args), PKG_TIMEOUT, "pkg")?;
    check_search_status(
        cmd,
        output.status.success() || is_zypper_exit(mgr, &output, &[104, 106]),
        output.status.code(),
        &output.stderr,
    )?;

    let stdout = String::from_utf8_lossy(&output.stdout);
    let mut packages = parse_search_output(&stdout, mgr);
    if let Some(matcher) = name_matcher {
        packages.retain(|package| matcher.is_match(&package.name));
    }

    // Zypper natively includes install status in search output; for other
    // backends, cross-reference against the local installed package set.
    if mgr != PkgManager::Zypper {
        let installed = get_installed_names(mgr);
        for pkg in &mut packages {
            pkg.installed = installed.contains(&pkg.name);
        }
    }

    let total = packages.len();
    Ok(PkgSearchResult { packages, total })
}

/// Build the whole-name matcher for backends whose search returns more than
/// whole-name matches.
///
/// Apt may return virtual-package matches despite `--names-only`, and
/// `dnf search` matches substrings in names and summaries. Zypper and Brew
/// results are returned as the backend reports them.
fn whole_name_matcher(mgr: PkgManager, query: &str) -> Result<Option<Regex>, CoshError> {
    if !matches!(mgr, PkgManager::Apt | PkgManager::Dnf) {
        return Ok(None);
    }
    Regex::new(&glob_to_apt_regex(query))
        .map(Some)
        .map_err(|error| {
            CoshError::new(
                ErrorCode::InvalidInput,
                format!("invalid package search pattern '{query}': {error}"),
                "pkg",
            )
        })
}

// Search package names only and anchor both ends so the Apt regex preserves
// the portable glob's whole-name matching semantics.
fn glob_to_apt_regex(pattern: &str) -> String {
    let mut regex = String::with_capacity(pattern.len() + 2);
    regex.push('^');
    let mut chars = pattern.chars().peekable();

    while let Some(ch) = chars.next() {
        match ch {
            '*' => regex.push_str(".*"),
            '?' => regex.push('.'),
            '[' if chars.clone().any(|next| next == ']') => {
                regex.push('[');
                for class_char in chars.by_ref() {
                    regex.push(class_char);
                    if class_char == ']' {
                        break;
                    }
                }
            }
            '[' => regex.push_str(r"\["),
            '.' | '+' | '(' | ')' | '{' | '}' | '|' | '^' | '$' | '\\' | ']' => {
                regex.push('\\');
                regex.push(ch);
            }
            _ => regex.push(ch),
        }
    }

    regex.push('$');
    regex
}

fn check_search_status(
    cmd: &str,
    success: bool,
    status_code: Option<i32>,
    stderr: &[u8],
) -> Result<(), CoshError> {
    if success {
        return Ok(());
    }

    let status = status_code.map_or_else(
        || "terminated without an exit code".to_string(),
        |code| format!("exit code {code}"),
    );
    let stderr = String::from_utf8_lossy(stderr);
    let detail = stderr.trim();
    let message = if detail.is_empty() {
        format!("{cmd} failed to process the search query ({status})")
    } else {
        format!("{cmd} failed to process the search query ({status}): {detail}")
    };

    Err(CoshError::new(ErrorCode::PkgBackendError, message, "pkg")
        .recoverable(true)
        .with_hint("Review the search query for the selected package manager's pattern syntax"))
}

/// List installed packages on the detected distro.
///
/// Only installed packages are returned. Packages that are available in the
/// repositories but not installed are never listed; callers looking for those
/// use [`pkg_search`].
pub fn pkg_list(distro: &Distro) -> Result<PkgListResult, CoshError> {
    let mgr = distro.pkg_manager();
    let (cmd, args): (&str, Vec<&str>) = match mgr {
        // dnf5 reads a bare `installed` as a package name; dnf4 accepts both.
        PkgManager::Dnf => ("dnf", vec!["list", "--installed", "-q"]),
        PkgManager::Apt => (
            "dpkg-query",
            vec!["-W", "-f", "${Package}\t${Version}\t${db:Status-Abbrev}\n"],
        ),
        PkgManager::Zypper => ("zypper", vec!["se", "--installed-only", "-s"]),
        PkgManager::Brew => ("brew", vec!["list", "--versions"]),
        PkgManager::Unknown => {
            return Err(CoshError::new(
                ErrorCode::UnsupportedDistro,
                format!("No package manager detected for {}", distro),
                "pkg",
            ));
        }
    };

    let output = run_command(Command::new(cmd).args(&args), PKG_TIMEOUT, "pkg")?;

    // Installed packages still come from the local @System repository.
    let completed_search = is_zypper_exit(mgr, &output, &[104, 106]);
    if !output.status.success() && !completed_search {
        let stderr = String::from_utf8_lossy(&output.stderr);
        let mut message = format!(
            "{cmd} failed to list installed packages ({})",
            output.status
        );
        if !stderr.trim().is_empty() {
            message.push_str(": ");
            message.push_str(stderr.trim());
        }
        return Err(CoshError::new(ErrorCode::PkgBackendError, message, "pkg")
            .recoverable(true)
            .with_hint("Check the package manager and its local package database."));
    }

    let stdout = String::from_utf8_lossy(&output.stdout);
    let packages = match mgr {
        PkgManager::Dnf => parse_dnf_list_output(&stdout),
        PkgManager::Apt => parse_apt_list_output(&stdout),
        PkgManager::Zypper => parse_zypper_list_output(&stdout),
        PkgManager::Brew => parse_brew_list_output(&stdout),
        PkgManager::Unknown => vec![],
    };
    let total = packages.len();

    Ok(PkgListResult { packages, total })
}

/// Execute a package remove operation on the detected distro.
///
/// When `dry_run` is true, the package manager's simulation mode is used
/// to validate that the package is installed and *could* be removed without
/// actually modifying the system. For Brew, `brew list` is used instead.
/// See [`pkg_install`] for the dry-run guarantees each backend provides.
pub fn pkg_remove(
    distro: &Distro,
    package: &str,
    dry_run: bool,
) -> Result<PkgRemoveResult, CoshError> {
    validate_pkg_name(package)?;
    let mgr = distro.pkg_manager();
    if mgr == PkgManager::Apt {
        require_literal_apt_name(package)?;
    }

    // Brew has no native dry-run flag; check if the package is installed.
    if dry_run && mgr == PkgManager::Brew {
        let output = run_command(
            Command::new("brew").args(["list", "--versions", package]),
            PKG_TIMEOUT,
            "pkg",
        )?;
        if !output.status.success() {
            return Err(CoshError::new(
                ErrorCode::PkgNotFound,
                format!("package '{}' is not installed", package),
                "pkg",
            )
            .with_hint(PKG_LIST_INSTALLED_HINT));
        }
        return Ok(PkgRemoveResult {
            package: package.to_string(),
            version_removed: "(dry-run)".to_string(),
            dependencies_removed: vec![],
        });
    }

    let (cmd, args) = match mgr {
        PkgManager::Dnf => ("dnf", build_dnf_remove_args(package, dry_run)),
        PkgManager::Apt => ("apt-get", build_apt_remove_args(package, dry_run)),
        PkgManager::Zypper => ("zypper", build_zypper_remove_args(package, dry_run)),
        PkgManager::Brew => ("brew", vec!["uninstall", package]),
        PkgManager::Unknown => {
            return Err(CoshError::new(
                ErrorCode::UnsupportedDistro,
                format!("No package manager detected for {}", distro),
                "pkg",
            ));
        }
    };

    let output = run_command(&mut pkg_command(cmd, &args, dry_run), PKG_TIMEOUT, "pkg")?;
    classify_remove_output(package, dry_run, mgr, cmd, &output)
}

fn classify_remove_output(
    package: &str,
    dry_run: bool,
    mgr: PkgManager,
    cmd: &str,
    output: &Output,
) -> Result<PkgRemoveResult, CoshError> {
    if output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        let stdout = String::from_utf8_lossy(&output.stdout);
        // apt and dnf can exit successfully when there is nothing to remove.
        if is_remove_not_found(&stderr, &stdout) {
            if dry_run {
                // Dry-run pre-check: package is not installed, report PkgNotFound
                Err(CoshError::new(
                    ErrorCode::PkgNotFound,
                    format!("package '{}' is not installed", package),
                    "pkg",
                )
                .with_hint(PKG_LIST_INSTALLED_HINT))
            } else {
                // Regular remove: preserve PkgBackendError for backward compat
                Err(CoshError::new(
                    ErrorCode::PkgBackendError,
                    format!("package '{}' is not installed", package),
                    "pkg",
                )
                .recoverable(true)
                .with_hint(PKG_LIST_INSTALLED_HINT))
            }
        } else {
            Ok(PkgRemoveResult {
                package: package.to_string(),
                version_removed: if dry_run {
                    "(dry-run)".to_string()
                } else {
                    String::new()
                },
                dependencies_removed: vec![],
            })
        }
    } else {
        let stderr = String::from_utf8_lossy(&output.stderr);
        let stdout = String::from_utf8_lossy(&output.stdout);
        if is_remove_not_found(&stderr, &stdout) || is_pkg_not_found(&stderr, &stdout, mgr) {
            if dry_run {
                Err(CoshError::new(
                    ErrorCode::PkgNotFound,
                    format!("package '{}' is not installed", package),
                    "pkg",
                )
                .with_hint(PKG_LIST_INSTALLED_HINT))
            } else {
                Err(CoshError::new(
                    ErrorCode::PkgBackendError,
                    format!("package '{}' is not installed", package),
                    "pkg",
                )
                .recoverable(true)
                .with_hint(PKG_LIST_INSTALLED_HINT))
            }
        } else if dry_run && mgr == PkgManager::Dnf && is_dnf_dry_run_abort(&stderr, &stdout) {
            // dnf exits 1 once it declines the resolved transaction, so the
            // simulation succeeded: the package is removable.
            Ok(PkgRemoveResult {
                package: package.to_string(),
                version_removed: "(dry-run)".to_string(),
                dependencies_removed: vec![],
            })
        } else {
            Err(CoshError::new(
                ErrorCode::PkgBackendError,
                format!("{} remove failed: {}", cmd, stderr.trim()),
                "pkg",
            ))
        }
    }
}

// --- Backend invocation ---

/// apt-get reinterprets an argument that is not an exact package name: a
/// trailing `-` or `+` flips install and remove, and `.` or `+` make it a regex.
/// Require an exact match for names that can be rewritten this way.
fn require_literal_apt_name(package: &str) -> Result<(), CoshError> {
    if !(package.ends_with('-') || package.contains(['.', '+'])) {
        return Ok(());
    }
    let not_found = || {
        CoshError::new(
            ErrorCode::PkgNotFound,
            format!("no package is named exactly '{package}'"),
            "pkg",
        )
        .with_hint(pkg_search_hint(package))
    };
    let (name, arch) = package.split_once(':').unwrap_or((package, ""));
    // No architecture name ends in `-` or `+`, so here it is apt's action suffix.
    if arch.ends_with(['-', '+']) {
        return Err(not_found());
    }
    let output = run_command(
        Command::new("apt-cache").args(["--all-names", "pkgnames", "--", name]),
        PKG_TIMEOUT,
        "pkg",
    )?;
    if !output.status.success() {
        return Err(CoshError::new(
            ErrorCode::PkgBackendError,
            format!(
                "apt-cache pkgnames failed: {}",
                String::from_utf8_lossy(&output.stderr).trim()
            ),
            "pkg",
        )
        .recoverable(true));
    }
    if String::from_utf8_lossy(&output.stdout)
        .lines()
        .any(|line| line == name)
    {
        Ok(())
    } else {
        Err(not_found())
    }
}

/// Build a package-manager invocation.
///
/// Dry-run invocations pin the backend's locale to `C`: their entire result is
/// derived from the backend's messages — dnf reports a completed simulation
/// only by declining the transaction — so a translated message would silently
/// reroute the outcome. `LANGUAGE` is pinned as well because dnf resolves
/// messages through Python's gettext, which honors `LANGUAGE` even under a `C`
/// locale.
///
/// Real invocations keep the caller's environment. They run rpm scriptlets and
/// package-manager plugins that inherit it, so overriding the locale there
/// would change more than the diagnostics this module classifies.
fn pkg_command(program: &str, args: &[&str], dry_run: bool) -> Command {
    let mut command = Command::new(program);
    command.args(args);
    if dry_run {
        command.env("LC_ALL", "C").env("LANGUAGE", "C");
    }
    command
}

// --- Detection helpers (extracted for testability) ---

/// Detect whether install/remove output indicates the package was not found
/// in any enabled repository.
fn is_pkg_not_found(stderr: &str, stdout: &str, mgr: PkgManager) -> bool {
    match mgr {
        PkgManager::Dnf => {
            stderr.contains("No match for argument")
                || stderr.contains("no package matched")
                || stdout.contains("No match for argument")
                || stdout.contains("no package matched")
        }
        PkgManager::Apt => {
            stderr.contains("Unable to locate package")
                || stdout.contains("Unable to locate package")
        }
        PkgManager::Zypper => stderr.contains("not found") || stdout.contains("not found"),
        PkgManager::Brew => {
            stderr.contains("No available formula") || stderr.contains("No formula or cask")
        }
        PkgManager::Unknown => false,
    }
}

/// Detect zypper completing with one of its informational exit codes: 104 when
/// nothing matched, 106 when it skipped a repository that failed to refresh.
fn is_zypper_exit(mgr: PkgManager, output: &Output, codes: &[i32]) -> bool {
    mgr == PkgManager::Zypper
        && output
            .status
            .code()
            .is_some_and(|code| codes.contains(&code))
}

/// Detect whether install output indicates the package was already installed.
fn is_already_installed(stdout: &str) -> bool {
    stdout.contains("is already the newest")
        || stdout.contains("already installed")
        || stdout.contains("Nothing to do")
}

/// Detect whether remove output indicates the package was not found.
///
/// dnf4 and apt say so on stdout, dnf5 on stderr.
fn is_remove_not_found(stderr: &str, stdout: &str) -> bool {
    stdout.contains("No match for argument")
        || stdout.contains("No packages marked for removal")
        || stdout.contains("is not installed, so not removed")
        || stderr.contains("No packages to remove for argument")
}

/// Detect dnf declining the resolved transaction at the confirmation prompt,
/// which is how the dnf backend reports a completed dry-run: resolution
/// succeeded and dnf exited 1 in response to `--assumeno`.
///
/// dnf5 raises a confirmation-specific error, but dnf4 prints a bare
/// "Operation aborted." that it reuses for refusals raised *before* the prompt
/// (bootc protected paths, unsupported persistence, read-only `/usr`). Those
/// refusals mean a real invocation would fail too, so they are excluded
/// instead of being reported as a successful simulation.
///
/// dnf4 names those causes on the informational channel only, so this relies on
/// the caller pinning verbosity ([`DNF_PIN_DEBUGLEVEL`],
/// [`DNF_PIN_ERRORLEVEL`]); without it a quiet `dnf.conf` would strip the cause
/// and leave a refusal indistinguishable from a declined confirmation.
fn is_dnf_dry_run_abort(stderr: &str, stdout: &str) -> bool {
    let mentions = |needle: &str| stderr.contains(needle) || stdout.contains(needle);

    if mentions("usr_drift_protected_paths")
        || mentions("Persistent transactions aren't supported")
        || mentions("configured to be read-only")
    {
        return false;
    }

    mentions("Operation aborted by the user") || mentions("Operation aborted.")
}

// --- Argument builders ---

// dnf's default verbosity, pinned on the command line (which outranks
// `dnf.conf`) for dry-run invocations. `debuglevel=0` maps the informational
// output that names an abort's cause to a level above every real one, and
// `errorlevel=0` does the same to the abort message itself, so a site config
// could otherwise reduce a refused transaction to a bare, unclassifiable
// "Operation aborted." — see [`is_dnf_dry_run_abort`].
const DNF_PIN_DEBUGLEVEL: &str = "--setopt=debuglevel=2";
const DNF_PIN_ERRORLEVEL: &str = "--setopt=errorlevel=2";

// dnf has no `--dry-run` flag. `--assumeno` is the closest equivalent: dnf
// resolves the transaction, prints it, then exits 1 before downloading any
// package or opening the rpmdb for writing, and it keeps dnf from prompting on
// the stdin cosh inherits. `-y` is left out of the dry-run branch because dnf
// evaluates `assumeno` first, so pairing the two only implies a confirmation
// that never happens. `--downloadonly` and `--setopt=tsflags=test` are
// deliberately avoided: both fetch every package in the transaction, a far
// larger side effect than the simulation they would replace.
//
// No `--` before the package: dnf5 rejects it as an unknown argument, and
// `validate_pkg_name` has already refused names that start with `-`.

fn build_dnf_install_args(package: &str, dry_run: bool) -> Vec<&str> {
    if dry_run {
        vec![
            "install",
            "--assumeno",
            DNF_PIN_DEBUGLEVEL,
            DNF_PIN_ERRORLEVEL,
            package,
        ]
    } else {
        vec!["install", "-y", package]
    }
}

fn build_apt_install_args(package: &str, dry_run: bool) -> Vec<&str> {
    if dry_run {
        vec!["install", "--dry-run", "--", package]
    } else {
        vec!["install", "-y", "--", package]
    }
}

// `-y` also in a dry run: zypper still asks for confirmation there and exits 4
// when stdin has no answer. `--dry-run` keeps the system unchanged.
fn build_zypper_install_args(package: &str, dry_run: bool) -> Vec<&str> {
    if dry_run {
        vec!["install", "--dry-run", "-y", "--", package]
    } else {
        vec!["install", "-y", "--", package]
    }
}

fn build_dnf_remove_args(package: &str, dry_run: bool) -> Vec<&str> {
    if dry_run {
        vec![
            "remove",
            "--assumeno",
            DNF_PIN_DEBUGLEVEL,
            DNF_PIN_ERRORLEVEL,
            package,
        ]
    } else {
        vec!["remove", "-y", package]
    }
}

fn build_apt_remove_args(package: &str, dry_run: bool) -> Vec<&str> {
    if dry_run {
        vec!["remove", "--dry-run", "--", package]
    } else {
        vec!["remove", "-y", "--", package]
    }
}

fn build_zypper_remove_args(package: &str, dry_run: bool) -> Vec<&str> {
    if dry_run {
        vec!["remove", "--dry-run", "-y", "--", package]
    } else {
        vec!["remove", "-y", "--", package]
    }
}

// --- Installed package name lookup (for search cross-reference) ---

/// Query the set of installed package names from the local package database.
/// Returns an empty set on failure (graceful degradation).
fn get_installed_names(mgr: PkgManager) -> HashSet<String> {
    let result = match mgr {
        PkgManager::Dnf => run_command(
            Command::new("rpm").args(["-qa", "--qf", "%{NAME}\n"]),
            PKG_TIMEOUT,
            "pkg",
        ),
        // dpkg-query -W enumerates every status-database row, including
        // removed-but-not-purged (`rc`) packages; request the status
        // abbreviation so search and the apt list can both use current state.
        PkgManager::Apt => run_command(
            Command::new("dpkg-query").args(["-W", "-f", "${db:Status-Abbrev}\t${Package}\n"]),
            PKG_TIMEOUT,
            "pkg",
        ),
        PkgManager::Brew => run_command(
            Command::new("brew").args(["list", "--formula", "-1"]),
            PKG_TIMEOUT,
            "pkg",
        ),
        PkgManager::Zypper | PkgManager::Unknown => return HashSet::new(),
    };

    match result {
        Ok(o) if o.status.success() => {
            let stdout = String::from_utf8_lossy(&o.stdout);
            if mgr == PkgManager::Apt {
                parse_installed_names_with_status(&stdout)
            } else {
                parse_installed_names(&stdout)
            }
        }
        _ => HashSet::new(),
    }
}

/// Parse one-package-per-line output into a name set.
fn parse_installed_names(output: &str) -> HashSet<String> {
    output
        .lines()
        .map(|l| l.trim())
        .filter(|l| !l.is_empty())
        .map(|l| l.to_string())
        .collect()
}

fn dpkg_status_is_installed(status: &str) -> bool {
    // The first byte is the requested action. The second is the current state.
    status.trim().as_bytes().get(1) == Some(&b'i')
}

/// Parse installed names from `dpkg-query -W -f '${db:Status-Abbrev}\t${Package}\n'`.
fn parse_installed_names_with_status(output: &str) -> HashSet<String> {
    output
        .lines()
        .filter_map(|line| {
            let (status, name) = line.split_once('\t')?;
            dpkg_status_is_installed(status).then(|| name.trim().to_string())
        })
        .filter(|name| !name.is_empty())
        .collect()
}

// --- Output parsers (minimal, to be extended) ---

/// Query the installed version of a package after a successful install.
/// Falls back to parsing install output if the query fails.
fn parse_installed_version(package: &str, mgr: PkgManager) -> String {
    let result = match mgr {
        PkgManager::Dnf | PkgManager::Zypper => run_command(
            Command::new("rpm").args([
                "-q",
                "--qf",
                "%{INSTALLTIME} %{VERSION}-%{RELEASE}\n",
                package,
            ]),
            PKG_TIMEOUT,
            "pkg",
        ),
        PkgManager::Apt => run_command(
            Command::new("dpkg-query").args(["-W", "-f", "${Version}\n", package]),
            PKG_TIMEOUT,
            "pkg",
        ),
        PkgManager::Brew => run_command(
            Command::new("brew").args(["list", "--versions", package]),
            PKG_TIMEOUT,
            "pkg",
        ),
        PkgManager::Unknown => return String::new(),
    };
    match result {
        Ok(o) if o.status.success() => {
            let stdout = String::from_utf8_lossy(&o.stdout);
            let version = match mgr {
                // brew list --versions output: "name ver1 ver2", take the first version
                PkgManager::Brew => stdout.split_whitespace().nth(1),
                // Installed architectures of one package share a version.
                PkgManager::Apt => stdout.lines().next(),
                // Several kernels can be installed; report the latest install.
                _ => stdout
                    .lines()
                    .filter_map(|line| line.split_once(' '))
                    .max_by_key(|(time, _)| time.parse::<u64>().unwrap_or(0))
                    .map(|(_, version)| version),
            };
            version.unwrap_or("").trim().to_string()
        }
        _ => String::new(),
    }
}

fn parse_search_output(stdout: &str, mgr: PkgManager) -> Vec<PkgSearchEntry> {
    let mut results = Vec::new();

    match mgr {
        PkgManager::Dnf => {
            // dnf4 prints "name.arch : summary", dnf5 " name.arch\tsummary".
            // A dnf5 summary can contain " : ", so look for the tab first.
            for line in stdout.lines() {
                let fields = line.split_once('\t').or_else(|| line.split_once(" : "));
                if let Some((name_part, summary)) = fields {
                    let name = name_part
                        .rsplit_once('.')
                        .map_or(name_part, |(name, _)| name)
                        .trim();
                    results.push(PkgSearchEntry {
                        name: name.to_string(),
                        version: None,
                        summary: summary.trim().to_string(),
                        installed: false,
                    });
                }
            }
        }
        PkgManager::Apt => {
            // apt-cache search output: "name - description"
            for line in stdout.lines() {
                if let Some((name, desc)) = line.split_once(" - ") {
                    results.push(PkgSearchEntry {
                        name: name.trim().to_string(),
                        version: None,
                        summary: desc.trim().to_string(),
                        installed: false,
                    });
                }
            }
        }
        PkgManager::Zypper => {
            for line in zypper_table_rows(stdout) {
                let parts: Vec<&str> = line.split('|').collect();
                if parts.len() >= 3 {
                    results.push(PkgSearchEntry {
                        name: parts[1].trim().to_string(),
                        // zypper search output is S|Name|Summary|Type — no version column.
                        // parts[3] is Type (e.g. "package"), not a version string.
                        version: None,
                        summary: if parts.len() > 2 {
                            parts[2].trim().to_string()
                        } else {
                            String::new()
                        },
                        installed: parts[0].trim() == "i",
                    });
                }
            }
        }
        PkgManager::Brew => {
            // brew search output: one package name per line
            for line in stdout.lines() {
                let name = line.trim();
                if !name.is_empty() && !name.starts_with("==>") {
                    results.push(PkgSearchEntry {
                        name: name.to_string(),
                        version: None,
                        summary: String::new(),
                        installed: false,
                    });
                }
            }
        }
        PkgManager::Unknown => {}
    }

    results
}

// Repository progress can precede translated headings. The ASCII table rule
// identifies the records without depending on either text or line positions.
fn zypper_table_rows(output: &str) -> impl Iterator<Item = &str> {
    output
        .lines()
        .skip_while(|line| {
            !line.contains('+')
                || !line
                    .chars()
                    .all(|ch| matches!(ch, '-' | '+') || ch.is_ascii_whitespace())
        })
        .skip(1)
}

/// Parse `dnf list --installed -q` output.
///
/// Each line has the format: `package-name.arch  version  repo`
/// Skip header lines like "Installed Packages" or "Available Packages".
fn parse_dnf_list_output(output: &str) -> Vec<PkgListEntry> {
    let mut results = Vec::new();
    for line in output.lines() {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        // Skip dnf section headers (e.g. "Installed Packages", "Available Packages")
        if line.ends_with("Packages") || line.ends_with("packages") {
            continue;
        }
        let parts: Vec<&str> = line.split_whitespace().collect();
        if parts.len() >= 2 {
            // Validate that the first field contains a dot (name.arch format)
            if !parts[0].contains('.') {
                continue;
            }
            let (name, arch) = match parts[0].rsplit_once('.') {
                Some((n, a)) => (n.to_string(), Some(a.to_string())),
                None => (parts[0].to_string(), None),
            };
            let version = parts[1].to_string();
            let repo = parts.get(2).map(|s| s.to_string());
            results.push(PkgListEntry {
                name,
                version,
                arch,
                repo,
            });
        }
    }
    results
}

/// Parse `dpkg-query -W -f '${Package}\t${Version}\t${db:Status-Abbrev}\n'` output.
///
/// When the status field is present, only currently installed packages are included.
fn parse_apt_list_output(output: &str) -> Vec<PkgListEntry> {
    let mut results = Vec::new();
    for line in output.lines() {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        let parts: Vec<&str> = line.split('\t').collect();
        if parts.len() >= 3 {
            if !dpkg_status_is_installed(parts[2]) {
                continue;
            }
            results.push(PkgListEntry {
                name: parts[0].to_string(),
                version: parts[1].to_string(),
                arch: None,
                repo: None,
            });
        } else if parts.len() == 2 {
            // Fallback: some dpkg-query outputs may omit status
            results.push(PkgListEntry {
                name: parts[0].to_string(),
                version: parts[1].to_string(),
                arch: None,
                repo: None,
            });
        }
    }
    results
}

/// Parse `zypper se --installed-only -s` tabular output.
///
/// Parses pipe-separated columns after the ASCII table rule:
/// `status | name | type | version | arch | repo`
fn parse_zypper_list_output(output: &str) -> Vec<PkgListEntry> {
    let mut results = Vec::new();
    for line in zypper_table_rows(output) {
        let parts: Vec<&str> = line.split('|').collect();
        if parts.len() >= 4 {
            let name = parts[1].trim().to_string();
            let version = parts[3].trim().to_string();
            let arch = if parts.len() > 4 {
                let a = parts[4].trim();
                if a.is_empty() {
                    None
                } else {
                    Some(a.to_string())
                }
            } else {
                None
            };
            let repo = if parts.len() > 5 {
                let r = parts[5].trim();
                if r.is_empty() {
                    None
                } else {
                    Some(r.to_string())
                }
            } else {
                None
            };
            if !name.is_empty() {
                results.push(PkgListEntry {
                    name,
                    version,
                    arch,
                    repo,
                });
            }
        }
    }
    results
}

/// Parse `brew list --versions` output.
///
/// Each line has the format: `package-name version1 [version2 ...]`
fn parse_brew_list_output(output: &str) -> Vec<PkgListEntry> {
    let mut results = Vec::new();
    for line in output.lines() {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        let mut parts = line.splitn(2, ' ');
        let name = match parts.next() {
            Some(n) if !n.is_empty() => n.to_string(),
            _ => continue,
        };
        let version = parts.next().unwrap_or("").trim().to_string();
        results.push(PkgListEntry {
            name,
            version,
            arch: None,
            repo: None,
        });
    }
    results
}

// Recovery hints name the `cosh-cli` binary. `cosh` is the interactive shell
// entry and hands an unknown first word such as `pkg` to bash as a script
// path, so `cosh pkg ...` fails with "No such file or directory".
fn pkg_search_hint(package: &str) -> String {
    format!("Try 'cosh-cli pkg search {package}' to check availability")
}

const PKG_LIST_INSTALLED_HINT: &str =
    "Check installed packages with 'cosh-cli pkg list --installed'";

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_pkg_hints_name_the_cosh_cli_binary() {
        assert_eq!(
            pkg_search_hint("nginx"),
            "Try 'cosh-cli pkg search nginx' to check availability"
        );
        assert!(PKG_LIST_INSTALLED_HINT.contains("'cosh-cli pkg list --installed'"));
    }
    use crate::detect::{Distro, PkgManager};

    // --- parse_installed_version tests ---

    #[test]
    fn test_parse_installed_version_bash_matches_backend_ownership() {
        let distro = Distro::detect();
        let mgr = distro.pkg_manager();
        if mgr == PkgManager::Unknown {
            assert!(parse_installed_version("bash", mgr).is_empty());
            return;
        }
        let version = parse_installed_version("bash", mgr);
        if mgr == PkgManager::Brew {
            assert_eq!(
                !version.is_empty(),
                get_installed_names(mgr).contains("bash"),
                "brew version lookup must match formula ownership"
            );
        } else {
            assert!(!version.is_empty(), "Expected package-owned bash version");
        }
    }

    #[test]
    fn test_parse_installed_version_nonexistent() {
        let version = parse_installed_version("this-package-does-not-exist-xyz", PkgManager::Dnf);
        assert!(version.is_empty());
    }

    #[test]
    fn test_parse_installed_version_unknown_mgr() {
        let version = parse_installed_version("bash", PkgManager::Unknown);
        assert!(version.is_empty());
    }

    // --- dnf search output parsing ---

    #[test]
    fn test_parse_search_dnf() {
        let output = "nginx.x86_64 : A high performance web server\nnginx-filesystem.noarch : The basic directory layout for nginx";
        let results = parse_search_output(output, PkgManager::Dnf);
        assert_eq!(results.len(), 2);
        assert_eq!(results[0].name, "nginx");
        assert_eq!(results[0].summary, "A high performance web server");
        assert_eq!(results[1].name, "nginx-filesystem");
    }

    #[test]
    fn test_parse_search_dnf_preserves_dotted_names() {
        let output = "=== Name Matched: python3.11 ===\n\
                      python3.11.x86_64 : Version 3.11 of the Python interpreter\n\
                      python3.11-devel.aarch64 : Libraries and header files\n\
                      python3.11-docs.noarch : Documentation for Python 3.11\n";
        let results = parse_search_output(output, PkgManager::Dnf);
        let names: Vec<_> = results
            .iter()
            .map(|package| package.name.as_str())
            .collect();
        assert_eq!(names, ["python3.11", "python3.11-devel", "python3.11-docs"]);
        assert_eq!(results[0].summary, "Version 3.11 of the Python interpreter");
        assert_eq!(results[1].summary, "Libraries and header files");
        assert_eq!(results[2].summary, "Documentation for Python 3.11");
    }

    #[test]
    fn test_parse_search_dnf_without_arch() {
        let results = parse_search_output("kernel : Linux kernel", PkgManager::Dnf);
        assert_eq!(results.len(), 1);
        assert_eq!(results[0].name, "kernel");
        assert_eq!(results[0].summary, "Linux kernel");
    }

    #[test]
    fn test_parse_search_dnf_empty() {
        let output = "";
        let results = parse_search_output(output, PkgManager::Dnf);
        assert!(results.is_empty());
    }

    // --- apt search output parsing ---

    #[test]
    fn test_parse_search_apt() {
        let output = "nginx - small, powerful, scalable web/proxy server\nnginx-common - small, powerful, scalable web/proxy server - common files";
        let results = parse_search_output(output, PkgManager::Apt);
        assert_eq!(results.len(), 2);
        assert_eq!(results[0].name, "nginx");
        assert_eq!(
            results[0].summary,
            "small, powerful, scalable web/proxy server"
        );
        assert_eq!(results[1].name, "nginx-common");
    }

    #[test]
    fn test_parse_search_apt_empty() {
        let output = "";
        let results = parse_search_output(output, PkgManager::Apt);
        assert!(results.is_empty());
    }

    #[test]
    fn test_parse_search_apt_line_without_separator() {
        let output = "some random line without separator";
        let results = parse_search_output(output, PkgManager::Apt);
        assert!(results.is_empty());
    }

    #[test]
    fn test_glob_to_apt_regex() {
        for (glob, expected) in [
            ("lib*", "^lib.*$"),
            ("python-?", "^python-.$"),
            ("lib[0-9]*", "^lib[0-9].*$"),
            ("lib.foo+", r"^lib\.foo\+$"),
            ("lib[", r"^lib\[$"),
        ] {
            assert_eq!(glob_to_apt_regex(glob), expected, "glob: {glob}");
        }
    }

    // --- zypper search output parsing ---

    #[test]
    fn test_parse_search_zypper() {
        let output = "S | Name            | Summary                    | Type\n--+-----------------+-----------------------------+-------\ni | nginx           | A high performance web serv | package\n  | nginx-common    | Common files for nginx      | package";
        let results = parse_search_output(output, PkgManager::Zypper);
        assert_eq!(results.len(), 2);
        assert_eq!(results[0].name, "nginx");
        assert!(results[0].installed); // 'i' marker
        assert_eq!(results[0].version, None); // no version column in zypper search
        assert_eq!(results[1].name, "nginx-common");
        assert!(!results[1].installed); // empty marker
        assert_eq!(results[1].version, None);
    }

    #[test]
    fn test_parse_search_zypper_empty() {
        let output = "S | Name | Summary | Type\n--+------+------+------";
        let results = parse_search_output(output, PkgManager::Zypper);
        assert!(results.is_empty());
    }

    // --- Unknown package manager ---

    #[test]
    fn test_parse_search_unknown() {
        let output = "something";
        let results = parse_search_output(output, PkgManager::Unknown);
        assert!(results.is_empty());
    }

    // --- pkg_install with unsupported distro ---

    #[test]
    fn test_pkg_install_unsupported_distro() {
        let distro = Distro::Unknown("foobar".into());
        let result = pkg_install(&distro, "nginx", false);
        assert!(result.is_err());
        let err = result.unwrap_err();
        assert_eq!(err.code, ErrorCode::UnsupportedDistro);
    }

    // --- pkg_search with unsupported distro ---

    #[test]
    fn test_pkg_search_unsupported_distro() {
        let distro = Distro::Unknown("foobar".into());
        let result = pkg_search(&distro, "nginx");
        assert!(result.is_err());
        let err = result.unwrap_err();
        assert_eq!(err.code, ErrorCode::UnsupportedDistro);
    }

    #[test]
    fn test_pkg_search_backend_failure_is_propagated() {
        let err = check_search_status(
            "apt-cache",
            false,
            Some(100),
            b"Regex compilation error - Invalid regular expression",
        )
        .unwrap_err();

        assert_eq!(err.code, ErrorCode::PkgBackendError);
        assert!(err.recoverable);
        assert!(err.message.contains("apt-cache"));
        assert!(err.message.contains("search query"));
        assert!(err.message.contains("exit code 100"));
        assert!(err.message.contains("Regex compilation error"));
        assert!(err
            .hint
            .as_deref()
            .is_some_and(|hint| hint.contains("search query")));
    }

    #[test]
    fn test_pkg_search_backend_success_ignores_stderr() {
        assert!(check_search_status("dnf", true, Some(0), b"warning").is_ok());
    }

    #[test]
    fn whole_name_matcher_applies_to_name_matching_backends() {
        for mgr in [PkgManager::Apt, PkgManager::Dnf] {
            assert!(
                whole_name_matcher(mgr, "nginx").unwrap().is_some(),
                "{mgr:?} results must be filtered to whole-name matches"
            );
        }
        for mgr in [PkgManager::Zypper, PkgManager::Brew, PkgManager::Unknown] {
            assert!(
                whole_name_matcher(mgr, "nginx").unwrap().is_none(),
                "{mgr:?} results are returned as the backend reports them"
            );
        }
    }

    /// Re-exec stub test: a fake `dnf` on PATH answers every query with one
    /// whole-name match, one name-substring match and one summary-only match,
    /// mirroring `dnf search` for a plain term. RED before the fix (dnf results
    /// were returned unfiltered); GREEN after.
    #[test]
    #[cfg(unix)]
    fn pkg_search_dnf_keeps_only_whole_name_matches() {
        use std::os::unix::fs::PermissionsExt;

        const MARKER: &str = "COSH_PKG_TEST_DNF_SEARCH_INNER";
        if std::env::var_os(MARKER).is_some() {
            // Inner half: run against the stubs on PATH.
            let distro = Distro::Fedora {
                version: "40".to_string(),
            };

            let plain = pkg_search(&distro, "nginx").unwrap();
            assert_eq!(names(&plain), ["nginx"]);

            let prefix = pkg_search(&distro, "nginx*").unwrap();
            assert_eq!(names(&prefix), ["nginx", "nginx-mod-http"]);
            return;
        }

        // Outer half: build the stubs and re-exec this test.
        let dir = tempfile::tempdir().expect("tempdir");
        let dnf = dir.path().join("dnf");
        std::fs::write(
            &dnf,
            "#!/bin/sh
printf '%s\\n' \
  'nginx.x86_64 : Web server' \
  'nginx-mod-http.x86_64 : Extra module' \
  'unrelated.x86_64 : Other package with nginx in its summary'
",
        )
        .expect("write dnf stub");
        let rpm = dir.path().join("rpm");
        std::fs::write(&rpm, "#!/bin/sh\nexit 1\n").expect("write rpm stub");
        for stub in [&dnf, &rpm] {
            let mut perms = std::fs::metadata(stub).unwrap().permissions();
            perms.set_mode(0o755);
            std::fs::set_permissions(stub, perms).unwrap();
        }

        let exe = std::env::current_exe().expect("current exe");
        let output = std::process::Command::new(exe)
            .args([
                std::env::args().next().unwrap_or_default().as_str(),
                "--exact",
                "pkg::tests::pkg_search_dnf_keeps_only_whole_name_matches",
                "--nocapture",
            ])
            .env("PATH", dir.path())
            .env(MARKER, "1")
            .output()
            .expect("re-exec");

        assert!(
            output.status.success(),
            "inner half failed:\nstdout: {}\nstderr: {}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
    }

    fn names(result: &PkgSearchResult) -> Vec<&str> {
        result
            .packages
            .iter()
            .map(|package| package.name.as_str())
            .collect()
    }

    // --- pkg_remove with unsupported distro ---

    #[test]
    fn test_pkg_remove_unsupported_distro() {
        let distro = Distro::Unknown("foobar".into());
        let result = pkg_remove(&distro, "nginx", false);
        assert!(result.is_err());
        let err = result.unwrap_err();
        assert_eq!(err.code, ErrorCode::UnsupportedDistro);
    }

    // --- dry-run actually validates via the package manager ---

    #[test]
    fn test_pkg_install_dry_run() {
        // Dry-run now actually runs dnf --assumeno; skip if dnf is unavailable.
        if !Command::new("dnf")
            .arg("--version")
            .output()
            .is_ok_and(|o| o.status.success())
        {
            eprintln!("skipping: dnf not available");
            return;
        }
        let distro = Distro::Alinux {
            version: "3".into(),
        };
        // bash is available on every dnf-based system
        let result = pkg_install(&distro, "bash", true).unwrap();
        assert_eq!(result.package, "bash");
    }

    #[test]
    fn test_pkg_install_dry_run_nonexistent() {
        // Dry-run now actually runs dnf --assumeno; skip if dnf is unavailable.
        if !Command::new("dnf")
            .arg("--version")
            .output()
            .is_ok_and(|o| o.status.success())
        {
            eprintln!("skipping: dnf not available");
            return;
        }
        let distro = Distro::Alinux {
            version: "3".into(),
        };
        let result = pkg_install(&distro, "no-such-pkg-xyz-12345", true);
        assert!(result.is_err());
        let err = result.unwrap_err();
        assert_eq!(err.code, ErrorCode::PkgNotFound);
    }

    #[test]
    fn test_pkg_remove_dry_run() {
        // Dry-run now actually runs apt-get --dry-run; skip if apt-get is unavailable.
        if !Command::new("apt-get")
            .arg("--version")
            .output()
            .is_ok_and(|o| o.status.success())
        {
            eprintln!("skipping: apt-get not available");
            return;
        }
        let distro = Distro::Ubuntu {
            version: "22.04".into(),
        };
        // bash is installed on every Ubuntu system
        let result = pkg_remove(&distro, "bash", true);
        assert!(result.is_ok());
        assert_eq!(result.unwrap().package, "bash");
    }

    // --- argument builders ---

    #[test]
    fn test_build_dnf_install_args() {
        let args = build_dnf_install_args("nginx", false);
        assert_eq!(args, vec!["install", "-y", "nginx"]);
    }

    #[test]
    fn test_build_dnf_install_args_dry_run() {
        let args = build_dnf_install_args("nginx", true);
        assert_eq!(args[0], "install");
        assert_eq!(args[1], "--assumeno");
        assert!(!args.contains(&"--"), "dnf5 rejects the separator");
        assert_eq!(args.last(), Some(&"nginx"));
        assert!(!args.contains(&"-y"), "dry-run must not confirm");
    }

    #[test]
    fn test_build_apt_install_args() {
        let args = build_apt_install_args("nginx", false);
        assert_eq!(args, vec!["install", "-y", "--", "nginx"]);
    }

    #[test]
    fn test_build_apt_install_args_dry_run() {
        let args = build_apt_install_args("nginx", true);
        assert_eq!(args, vec!["install", "--dry-run", "--", "nginx"]);
    }

    #[test]
    fn test_build_zypper_install_args() {
        let args = build_zypper_install_args("nginx", false);
        assert_eq!(args, vec!["install", "-y", "--", "nginx"]);
    }

    #[test]
    fn test_build_zypper_install_args_dry_run() {
        let args = build_zypper_install_args("nginx", true);
        assert_eq!(args, vec!["install", "--dry-run", "-y", "--", "nginx"]);
    }

    #[test]
    fn test_build_dnf_remove_args() {
        let args = build_dnf_remove_args("nginx", false);
        assert_eq!(args, vec!["remove", "-y", "nginx"]);
    }

    #[test]
    fn test_build_dnf_remove_args_dry_run() {
        let args = build_dnf_remove_args("nginx", true);
        assert_eq!(args[0], "remove");
        assert_eq!(args[1], "--assumeno");
        assert!(!args.contains(&"--"), "dnf5 rejects the separator");
        assert_eq!(args.last(), Some(&"nginx"));
    }

    // is_dnf_dry_run_abort tells a declined confirmation from a pre-confirmation
    // refusal by the cause dnf reports alongside it, and dnf4 reports those
    // causes on the informational channel only. Losing this pinning would let a
    // quiet dnf.conf strip the cause and turn refusals into false successes.
    #[test]
    fn test_build_dnf_dry_run_args_pin_verbosity() {
        let install = build_dnf_install_args("nginx", true);
        let remove = build_dnf_remove_args("nginx", true);
        for args in [&install, &remove] {
            assert!(args.contains(&DNF_PIN_DEBUGLEVEL), "missing: {args:?}");
            assert!(args.contains(&DNF_PIN_ERRORLEVEL), "missing: {args:?}");
        }
    }

    // A dry-run that downloads the whole transaction defeats its purpose; guard
    // both dnf builders against reintroducing the download-based flags.
    #[test]
    fn test_build_dnf_dry_run_args_never_download() {
        let install = build_dnf_install_args("nginx", true);
        let remove = build_dnf_remove_args("nginx", true);
        for args in [&install, &remove] {
            assert!(!args.contains(&"--downloadonly"), "unexpected: {args:?}");
            assert!(
                !args.iter().any(|arg| arg.contains("tsflags")),
                "unexpected: {args:?}"
            );
        }
    }

    #[test]
    fn test_build_apt_remove_args() {
        let args = build_apt_remove_args("nginx", false);
        assert_eq!(args, vec!["remove", "-y", "--", "nginx"]);
    }

    #[test]
    fn test_build_zypper_remove_args() {
        let args = build_zypper_remove_args("nginx", false);
        assert_eq!(args, vec!["remove", "-y", "--", "nginx"]);
    }

    #[test]
    fn test_build_zypper_remove_args_dry_run() {
        let args = build_zypper_remove_args("nginx", true);
        assert_eq!(args, vec!["remove", "--dry-run", "-y", "--", "nginx"]);
    }

    #[test]
    fn test_pkg_install_and_remove_reject_leading_dash_before_backend() {
        let distro = Distro::Alinux {
            version: "4".into(),
        };
        for bad in ["--help", "--assumeyes", "-badname"] {
            let err = pkg_install(&distro, bad, true).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidInput, "install {bad:?}");
            let err = pkg_remove(&distro, bad, true).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidInput, "remove {bad:?}");
        }
    }

    // --- brew search output parsing ---

    #[test]
    fn test_parse_search_brew() {
        let output = "==> Formulae\nnginx\nnginx-full\n==> Casks\nnginxconfig";
        let results = parse_search_output(output, PkgManager::Brew);
        // Should skip "==> ..." header lines
        assert_eq!(results.len(), 3);
        assert_eq!(results[0].name, "nginx");
        assert_eq!(results[1].name, "nginx-full");
        assert_eq!(results[2].name, "nginxconfig");
    }

    #[test]
    fn test_parse_search_brew_empty() {
        let output = "";
        let results = parse_search_output(output, PkgManager::Brew);
        assert!(results.is_empty());
    }

    #[test]
    fn test_parse_search_brew_only_headers() {
        let output = "==> Formulae\n==> Casks";
        let results = parse_search_output(output, PkgManager::Brew);
        assert!(results.is_empty());
    }

    // --- brew dry-run tests ---

    #[test]
    fn test_pkg_install_dry_run_brew() {
        // Dry-run now actually runs `brew info`; skip if brew is unavailable.
        if !Command::new("brew")
            .arg("--version")
            .output()
            .is_ok_and(|o| o.status.success())
        {
            eprintln!("skipping: brew not available");
            return;
        }
        let distro = Distro::MacOS {
            version: "15.4".into(),
        };
        let result = pkg_install(&distro, "wget", true);
        assert!(result.is_ok());
        let r = result.unwrap();
        assert_eq!(r.package, "wget");
        assert_eq!(r.version, "(dry-run)");
    }

    #[test]
    fn test_pkg_install_dry_run_brew_nonexistent() {
        // Dry-run now actually runs `brew info`; skip if brew is unavailable.
        if !Command::new("brew")
            .arg("--version")
            .output()
            .is_ok_and(|o| o.status.success())
        {
            eprintln!("skipping: brew not available");
            return;
        }
        let distro = Distro::MacOS {
            version: "15.4".into(),
        };
        let result = pkg_install(&distro, "no-such-formula-xyz-12345", true);
        assert!(result.is_err());
        let err = result.unwrap_err();
        assert_eq!(err.code, ErrorCode::PkgNotFound);
    }

    #[test]
    fn test_pkg_remove_dry_run_brew() {
        // Dry-run now checks `brew list`; skip if brew is unavailable.
        if !Command::new("brew")
            .arg("--version")
            .output()
            .is_ok_and(|o| o.status.success())
        {
            eprintln!("skipping: brew not available");
            return;
        }
        let distro = Distro::MacOS {
            version: "15.4".into(),
        };
        // This may succeed or fail depending on whether wget is installed;
        // both outcomes are valid — we just verify it doesn't panic.
        let _ = pkg_remove(&distro, "wget", true);
    }

    // --- pkg_list parse tests ---

    #[test]
    fn test_parse_dnf_list_output() {
        let output = "nginx.x86_64                      1.24.0-1.fc39          @fedora\nbash.x86_64                       5.2.15-3.fc39          @anaconda";
        let results = parse_dnf_list_output(output);
        assert_eq!(results.len(), 2);
        assert_eq!(results[0].name, "nginx");
        assert_eq!(results[0].version, "1.24.0-1.fc39");
        assert_eq!(results[0].arch, Some("x86_64".to_string()));
        assert_eq!(results[0].repo, Some("@fedora".to_string()));
        assert_eq!(results[1].name, "bash");
        assert_eq!(results[1].version, "5.2.15-3.fc39");
        assert_eq!(results[1].arch, Some("x86_64".to_string()));
        assert_eq!(results[1].repo, Some("@anaconda".to_string()));
    }

    #[test]
    fn test_parse_dnf_list_output_with_header() {
        // dnf list installed may output a header even with -q in some versions
        let output = "Installed Packages\nnginx.x86_64                      1.24.0-1.fc39          @fedora\nbash.x86_64                       5.2.15-3.fc39          @anaconda";
        let results = parse_dnf_list_output(output);
        assert_eq!(results.len(), 2);
        assert_eq!(results[0].name, "nginx");
        assert_eq!(results[1].name, "bash");
    }

    #[test]
    fn test_parse_apt_list_output() {
        let output = "bash\t5.2-2ubuntu2\tii \n\
                      nginx\t1.24.0-1\thi \n\
                      wget\t1.21.3-1\tri \n\
                      jq\t1.6-2\tpi \n\
                      curl\t8.1.2-1\trc \n\
                      git\t2.43.0-1\tiU ";
        let results = parse_apt_list_output(output);
        let packages: Vec<_> = results
            .iter()
            .map(|entry| (entry.name.as_str(), entry.version.as_str()))
            .collect();
        assert_eq!(
            packages,
            [
                ("bash", "5.2-2ubuntu2"),
                ("nginx", "1.24.0-1"),
                ("wget", "1.21.3-1"),
                ("jq", "1.6-2"),
            ]
        );
    }

    #[test]
    fn test_parse_zypper_list_output() {
        let output = "S | Name         | Type    | Version       | Arch   | Repository\n--+--------------+---------+---------------+--------+-----------\ni | bash         | package | 5.2-1.1       | x86_64 | repo-oss\ni | nginx        | package | 1.24.0-1.1    | x86_64 | repo-oss";
        let results = parse_zypper_list_output(output);
        assert_eq!(results.len(), 2);
        assert_eq!(results[0].name, "bash");
        assert_eq!(results[0].version, "5.2-1.1");
        assert_eq!(results[0].arch, Some("x86_64".to_string()));
        assert_eq!(results[0].repo, Some("repo-oss".to_string()));
        assert_eq!(results[1].name, "nginx");
        assert_eq!(results[1].version, "1.24.0-1.1");
    }

    #[test]
    fn test_parse_brew_list_output() {
        let output = "nginx 1.25.4\nwget 1.21.4\ncurl 8.6.0 8.5.0";
        let results = parse_brew_list_output(output);
        assert_eq!(results.len(), 3);
        assert_eq!(results[0].name, "nginx");
        assert_eq!(results[0].version, "1.25.4");
        assert_eq!(results[1].name, "wget");
        assert_eq!(results[1].version, "1.21.4");
        assert_eq!(results[2].name, "curl");
        assert_eq!(results[2].version, "8.6.0 8.5.0");
    }

    #[test]
    fn test_parse_dnf_list_empty() {
        let output = "";
        let results = parse_dnf_list_output(output);
        assert!(results.is_empty());
    }

    #[test]
    fn test_pkg_list_unsupported() {
        let distro = Distro::Unknown("foobar".into());
        let result = pkg_list(&distro);
        assert!(result.is_err());
        let err = result.unwrap_err();
        assert_eq!(err.code, ErrorCode::UnsupportedDistro);
    }

    // --- is_already_installed / is_remove_not_found detection tests ---

    #[test]
    fn test_detect_already_installed_apt() {
        let stdout = "Reading package lists... Done\nBuilding dependency tree... Done\nhtop is already the newest version (3.2.2-2).\n0 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.";
        assert!(is_already_installed(stdout));
    }

    #[test]
    fn test_detect_already_installed_dnf() {
        let stdout = "Last metadata expiration check: 0:30:00 ago.\nPackage vim-minimal-3:9.0.2092-13.alnx4.x86_64 is already installed.\nNothing to do.\nComplete!";
        assert!(is_already_installed(stdout));
    }

    #[test]
    fn test_detect_remove_not_found_dnf_no_match() {
        let stdout = "No match for argument: nonexist-pkg\nNo packages marked for removal.\nDependencies resolved.\nNothing to do.\nComplete!";
        assert!(is_remove_not_found("", stdout));
    }

    #[test]
    fn test_detect_remove_not_found_dnf_no_packages_marked() {
        let stdout = "No packages marked for removal.\nDependencies resolved.\nNothing to do.";
        assert!(is_remove_not_found("", stdout));
    }

    const APT_NOT_INSTALLED: &str = "Reading package lists...\n\
        Building dependency tree...\n\
        Reading state information...\n\
        Package 'hello' is not installed, so not removed\n\
        0 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.\n";

    #[test]
    fn test_detect_remove_not_found_apt() {
        assert!(is_remove_not_found("", APT_NOT_INSTALLED));
    }

    #[test]
    fn test_apt_remove_not_installed_with_success_status() {
        let output = Output {
            status: std::process::ExitStatus::default(),
            stdout: APT_NOT_INSTALLED.as_bytes().to_vec(),
            stderr: vec![],
        };
        let classify = |dry_run| {
            classify_remove_output("hello", dry_run, PkgManager::Apt, "apt-get", &output)
                .unwrap_err()
        };
        let preview = classify(true);
        assert_eq!(preview.code, ErrorCode::PkgNotFound);
        assert_eq!(preview.hint.as_deref(), Some(PKG_LIST_INSTALLED_HINT));
        let remove = classify(false);
        assert_eq!(remove.code, ErrorCode::PkgBackendError);
        assert!(remove.recoverable);
    }

    // --- pkg_command locale scoping ---

    // The locale override exists only to keep dry-run classification readable.
    // Real invocations must inherit the caller's environment because rpm
    // scriptlets and package-manager plugins run inside it.
    #[test]
    fn test_pkg_command_pins_locale_for_dry_run() {
        let command = pkg_command("dnf", &["install", "--assumeno", "nginx"], true);
        let names: Vec<String> = command
            .get_envs()
            .map(|(key, _)| key.to_string_lossy().into_owned())
            .collect();
        assert!(names.contains(&"LC_ALL".to_string()));
        assert!(names.contains(&"LANGUAGE".to_string()));
    }

    #[test]
    fn test_pkg_command_keeps_locale_for_real_run() {
        let command = pkg_command("dnf", &["install", "-y", "nginx"], false);
        assert_eq!(command.get_envs().count(), 0);
    }

    // --- is_dnf_dry_run_abort detection tests ---

    // A bare abort with no cause reported means the confirmation was declined:
    // the dry-run args pin dnf's verbosity so a suppressed cause cannot reach
    // this point. See test_build_dnf_dry_run_args_pin_verbosity.
    #[test]
    fn test_detect_dnf_dry_run_abort_stderr() {
        let stderr = "Error: Operation aborted.";
        assert!(is_dnf_dry_run_abort(stderr, ""));
    }

    #[test]
    fn test_detect_dnf_dry_run_abort_stdout() {
        let stdout = "Transaction Summary\n=====\nInstall  2 Packages\n\nOperation aborted.";
        assert!(is_dnf_dry_run_abort("", stdout));
    }

    #[test]
    fn test_detect_dnf_dry_run_abort_false_positive() {
        let stderr = "Error: Transaction test error: file conflict";
        assert!(!is_dnf_dry_run_abort(stderr, "Dependencies resolved."));
    }

    #[test]
    fn test_detect_dnf5_dry_run_abort_by_user() {
        let stderr = "Error: Operation aborted by the user.";
        assert!(is_dnf_dry_run_abort(stderr, ""));
    }

    // dnf reuses the "Operation aborted" prefix for refusals raised before the
    // confirmation prompt. A real invocation cannot apply those transactions,
    // so the dry-run must surface the error instead of claiming success.
    #[test]
    fn test_detect_dnf_dry_run_abort_rejects_protected_paths() {
        let stderr = "Error: Operation aborted. Pass --setopt=usr_drift_protected_paths=";
        assert!(!is_dnf_dry_run_abort(stderr, ""));
    }

    #[test]
    fn test_detect_dnf_dry_run_abort_rejects_bootc_persist() {
        let stderr = "Error: Operation aborted.";
        let stdout = "Persistent transactions aren't supported on bootc systems.";
        assert!(!is_dnf_dry_run_abort(stderr, stdout));
    }

    #[test]
    fn test_detect_dnf_dry_run_abort_rejects_read_only_bootc() {
        let stderr = "Error: Operation aborted.";
        let stdout = "This bootc system is configured to be read-only.";
        assert!(!is_dnf_dry_run_abort(stderr, stdout));
    }

    // --- is_pkg_not_found detection tests ---

    #[test]
    fn test_is_pkg_not_found_dnf_stderr() {
        let stderr = "Error: No match for argument: no-such-pkg-xyz";
        assert!(is_pkg_not_found(stderr, "", PkgManager::Dnf));
    }

    #[test]
    fn test_is_pkg_not_found_dnf_stdout() {
        let stdout = "No match for argument: no-such-pkg-xyz\nNo packages marked for installation.";
        assert!(is_pkg_not_found("", stdout, PkgManager::Dnf));
    }

    #[test]
    fn test_is_pkg_not_found_dnf_no_match() {
        let stderr = "Error: no package matched for no-such-pkg";
        assert!(is_pkg_not_found(stderr, "", PkgManager::Dnf));
    }

    #[test]
    fn test_is_pkg_not_found_dnf_false_positive() {
        let stderr = "Some other error occurred";
        assert!(!is_pkg_not_found(stderr, "", PkgManager::Dnf));
    }

    #[test]
    fn test_is_pkg_not_found_apt() {
        let stderr = "E: Unable to locate package no-such-pkg-xyz";
        assert!(is_pkg_not_found(stderr, "", PkgManager::Apt));
    }

    #[test]
    fn test_is_pkg_not_found_apt_stdout() {
        let stdout = "E: Unable to locate package no-such-pkg-xyz";
        assert!(is_pkg_not_found("", stdout, PkgManager::Apt));
    }

    #[test]
    fn test_is_pkg_not_found_apt_false_positive() {
        // "E: Failed to fetch" is a network/repo error, NOT "package not found"
        let stderr = "E: Failed to fetch some-other-thing";
        assert!(!is_pkg_not_found(stderr, "", PkgManager::Apt));
    }

    #[test]
    fn test_is_pkg_not_found_zypper() {
        let stderr = "Package 'no-such-pkg-xyz' not found.";
        assert!(is_pkg_not_found(stderr, "", PkgManager::Zypper));
    }

    #[test]
    fn test_is_pkg_not_found_brew() {
        let stderr = "Error: No available formula with the name \"no-such-formula-xyz\".";
        assert!(is_pkg_not_found(stderr, "", PkgManager::Brew));
    }

    #[test]
    fn test_is_pkg_not_found_brew_cask() {
        let stderr = "Error: No formula or cask with the name \"no-such-pkg\".";
        assert!(is_pkg_not_found(stderr, "", PkgManager::Brew));
    }

    #[test]
    fn test_is_pkg_not_found_unknown() {
        assert!(!is_pkg_not_found(
            "not found",
            "not found",
            PkgManager::Unknown
        ));
    }

    // --- parse_installed_names tests ---

    #[test]
    fn test_parse_installed_names_rpm_output() {
        let output = "bash\ncoreutils\nnginx\ncurl\n";
        let names = parse_installed_names(output);
        assert_eq!(names.len(), 4);
        assert!(names.contains("bash"));
        assert!(names.contains("nginx"));
        assert!(!names.contains("wget"));
    }

    #[test]
    fn test_parse_installed_names_dpkg_output() {
        let output = "bash\napt\ndpkg\nlibssl3\n";
        let names = parse_installed_names(output);
        assert_eq!(names.len(), 4);
        assert!(names.contains("bash"));
        assert!(names.contains("dpkg"));
    }

    #[test]
    fn test_parse_installed_names_brew_output() {
        let output = "nginx\nwget\ncurl\n";
        let names = parse_installed_names(output);
        assert_eq!(names.len(), 3);
        assert!(names.contains("nginx"));
        assert!(names.contains("wget"));
    }

    #[test]
    fn test_parse_installed_names_empty() {
        let names = parse_installed_names("");
        assert!(names.is_empty());
    }

    #[test]
    fn test_parse_installed_names_with_blank_lines() {
        let output = "bash\n\n  \nnginx\n";
        let names = parse_installed_names(output);
        assert_eq!(names.len(), 2);
        assert!(names.contains("bash"));
        assert!(names.contains("nginx"));
    }

    // --- parse_installed_names_with_status tests (apt search gate) ---

    #[test]
    fn parse_installed_names_with_status_keeps_only_installed_rows() {
        let output = "ii \tnginx\n\
                      hi \theld-pkg\n\
                      ri \tremove-pending\n\
                      pi \tpurge-pending\n\
                      rc \texim4-config\n\
                      un \tghost-pkg\n\
                      iU \tunpacked-pkg\n";
        let names = parse_installed_names_with_status(output);
        assert_eq!(
            names,
            ["nginx", "held-pkg", "remove-pending", "purge-pending"]
                .map(str::to_owned)
                .into_iter()
                .collect::<HashSet<_>>()
        );
    }

    #[test]
    fn parse_installed_names_with_status_ignores_malformed_lines() {
        // Blank lines and a line without a tab are skipped without panicking
        // — the graceful-degradation contract of the surrounding helper.
        let output = "\nii \tnginx\nno-tab-here\n\nrc\tleftover\ni\tshort-status\n";
        let names = parse_installed_names_with_status(output);
        assert_eq!(names.len(), 1);
        assert!(names.contains("nginx"));
    }

    /// Re-exec stub test: a fake `dpkg-query` on PATH inspects its own `-f`
    /// argument and serves the status-tagged format only when asked for it.
    /// RED before the fix (the plain `${Package}` format makes the set
    /// contain the rc package); GREEN after. Also pins the argument shape:
    /// reverting the `-f` format fails the same test.
    #[test]
    #[cfg(unix)]
    fn get_installed_names_apt_reports_only_currently_installed_packages() {
        use std::os::unix::fs::PermissionsExt;

        const MARKER: &str = "COSH_PKG_TEST_DPKG_INNER";
        if std::env::var_os(MARKER).is_some() {
            // Inner half: run against the stub on PATH.
            let names = get_installed_names(PkgManager::Apt);
            assert!(
                names.contains("nginx"),
                "installed (ii) package must be in the set: {names:?}"
            );
            assert!(
                names.contains("held-pkg"),
                "held and still installed (hi) package must be in the set: {names:?}"
            );
            assert!(
                !names.contains("exim4-config"),
                "removed-but-not-purged (rc) package must NOT be in the set: {names:?}"
            );
            return;
        }

        // Outer half: build the stub and re-exec this test.
        let dir = tempfile::tempdir().expect("tempdir");
        let stub = dir.path().join("dpkg-query");
        std::fs::write(
            &stub,
            "#!/bin/sh
# Fake dpkg-query: answer from the -f format we are given.
case \"$*\" in
  *Status-Abbrev*)
    printf 'ii \\tnginx\\nhi \\theld-pkg\\nrc\\texim4-config\\n'
    ;;
  *)
    printf 'nginx\\nheld-pkg\\nexim4-config\\n'
    ;;
esac
",
        )
        .expect("write stub");
        let mut perms = std::fs::metadata(&stub).unwrap().permissions();
        perms.set_mode(0o755);
        std::fs::set_permissions(&stub, perms).unwrap();

        let exe = std::env::current_exe().expect("current exe");
        let output = std::process::Command::new(exe)
            .args([
                std::env::args().next().unwrap_or_default().as_str(),
                "--exact",
                "pkg::tests::get_installed_names_apt_reports_only_currently_installed_packages",
                "--nocapture",
            ])
            .env("PATH", dir.path())
            .env(MARKER, "1")
            .output()
            .expect("re-exec");

        assert!(
            output.status.success(),
            "inner half failed:\nstdout: {}\nstderr: {}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
    }

    #[test]
    fn test_search_marks_installed_dnf() {
        let search_output = "bash.x86_64 : The GNU Bourne Again shell\n\
                             nginx.x86_64 : A high performance web server\n\
                             python3.11.x86_64 : Python interpreter\n\
                             python3.11-devel.x86_64 : Python development files\n";
        let mut packages = parse_search_output(search_output, PkgManager::Dnf);

        let mut installed_set = HashSet::new();
        installed_set.insert("bash".to_string());
        installed_set.insert("python3.11".to_string());

        for pkg in &mut packages {
            pkg.installed = installed_set.contains(&pkg.name);
        }

        assert_eq!(packages.len(), 4);
        assert!(packages[0].installed); // bash is installed
        assert!(!packages[1].installed); // nginx is not
        assert!(packages[2].installed);
        assert!(!packages[3].installed);
    }

    #[test]
    fn test_search_marks_installed_apt() {
        let search_output =
            "bash - The GNU Bourne Again shell\nnginx - A high performance web server\n";
        let mut packages = parse_search_output(search_output, PkgManager::Apt);

        let mut installed_set = HashSet::new();
        installed_set.insert("bash".to_string());
        installed_set.insert("nginx".to_string());

        for pkg in &mut packages {
            pkg.installed = installed_set.contains(&pkg.name);
        }

        assert_eq!(packages.len(), 2);
        assert!(packages[0].installed);
        assert!(packages[1].installed);
    }

    // --- Issue #1565: version should be None (omitted) not empty string ---

    #[test]
    fn test_parse_search_dnf_version_is_none() {
        let output = "nginx.x86_64 : A high performance web server\n";
        let results = parse_search_output(output, PkgManager::Dnf);
        assert_eq!(results.len(), 1);
        assert_eq!(results[0].version, None);
    }

    #[test]
    fn test_parse_search_apt_version_is_none() {
        let output = "nginx - small, powerful, scalable web/proxy server\n";
        let results = parse_search_output(output, PkgManager::Apt);
        assert_eq!(results.len(), 1);
        assert_eq!(results[0].version, None);
    }

    #[test]
    fn test_parse_search_brew_version_is_none() {
        let output = "nginx\n";
        let results = parse_search_output(output, PkgManager::Brew);
        assert_eq!(results.len(), 1);
        assert_eq!(results[0].version, None);
    }

    #[test]
    fn test_parse_search_zypper_no_version_column_is_none() {
        // Standard zypper search has S|Name|Summary|Type — no version column.
        // When parts[3] is the Type field ("package"), it is not a real version,
        // but the parser currently maps it. This test verifies the 3-column case
        // where version is correctly None.
        let output = "S | Name | Summary\n--+------+------\n  | nginx | A web server";
        let results = parse_search_output(output, PkgManager::Zypper);
        assert_eq!(results.len(), 1);
        assert_eq!(results[0].version, None);
    }

    #[test]
    fn test_pkg_search_entry_omits_none_version_in_json() {
        let entry = PkgSearchEntry {
            name: "nginx".to_string(),
            version: None,
            summary: "A web server".to_string(),
            installed: false,
        };
        let json = serde_json::to_string(&entry).unwrap();
        assert!(
            !json.contains("\"version\""),
            "version field should be omitted when None, got: {}",
            json
        );
    }

    #[test]
    fn test_pkg_search_entry_includes_some_version_in_json() {
        let entry = PkgSearchEntry {
            name: "nginx".to_string(),
            version: Some("1.24.0".to_string()),
            summary: "A web server".to_string(),
            installed: false,
        };
        let json = serde_json::to_string(&entry).unwrap();
        assert!(
            json.contains("\"version\":\"1.24.0\""),
            "version field should be present when Some, got: {}",
            json
        );
    }
}
