use super::{GenericSpec, PathMode, ReadonlySpec, SubcommandSpec, Validator};

// Git has no built-in readonly entry: git subcommands can reach repo-embedded
// programs (core.fsmonitor, diff.<driver>.textconv, gpg.program, promisor lazy
// fetch, pagers) and shell-expansion injection that the lexical classifier
// cannot rule out, so default auto mode asks for every git command. Operators
// can re-enable specific forms through shell.readonly overrides.

// ── Subcommand dispatch: cargo ──
// `cargo metadata` and `cargo tree` are intentionally NOT auto-allowed: both
// load `.cargo/config.toml` from the workspace or ancestor directories and
// invoke `[build] rustc` / `rustc-wrapper` / `rustc-workspace-wrapper` (as well
// as credential providers or git fetchers), enabling arbitrary code execution
// in untrusted repositories without user approval. Operators can re-enable
// specific forms through `shell.readonly` overrides.
pub(super) const CARGO: ReadonlySpec = ReadonlySpec {
    command: "cargo",
    validator: Validator::Subcommand(SubcommandSpec {
        deny_args: &[],
        subcommands: &[("--version", Validator::Bare)],
    }),
};

// ── Subcommand dispatch: docker ──
pub(super) const DOCKER: ReadonlySpec = ReadonlySpec {
    command: "docker",
    validator: Validator::Subcommand(SubcommandSpec {
        deny_args: &[],
        subcommands: &[
            (
                "ps",
                Validator::Generic(GenericSpec {
                    short_flags: "aqns",
                    long_flags: &["--no-trunc", "--latest", "--last", "--size"],
                    value_flags: &[
                        ("--format", None),
                        ("-f", None),
                        ("--filter", None),
                        ("-n", Some(10_000)),
                    ],
                    deny_flags: &[],
                    path_mode: PathMode::None,
                    bare_number_max: 0,
                }),
            ),
            (
                "images",
                Validator::Generic(GenericSpec {
                    short_flags: "aq",
                    long_flags: &["--no-trunc", "--digests"],
                    value_flags: &[("--format", None), ("-f", None), ("--filter", None)],
                    deny_flags: &[],
                    path_mode: PathMode::Unchecked,
                    bare_number_max: 0,
                }),
            ),
            (
                "inspect",
                Validator::Generic(GenericSpec {
                    short_flags: "s",
                    long_flags: &["--size"],
                    value_flags: &[("--format", None), ("--type", None), ("-f", None)],
                    deny_flags: &[],
                    path_mode: PathMode::Unchecked,
                    bare_number_max: 0,
                }),
            ),
            ("version", Validator::Bare),
            ("info", Validator::Bare),
        ],
    }),
};

// ── Subcommand dispatch: kubectl ──
// Cluster-facing commands load kubeconfig and may execute an `exec` credential
// plugin on the host. Deny every built-in eligible subcommand; operators can
// opt in through an explicit runtime override when that environment is trusted.
pub(super) const KUBECTL: ReadonlySpec = ReadonlySpec {
    command: "kubectl",
    validator: Validator::Subcommand(SubcommandSpec {
        deny_args: &["get", "describe", "version", "top"],
        subcommands: &[
            (
                "get",
                Validator::Generic(GenericSpec {
                    short_flags: "Aw",
                    long_flags: &[
                        "--all-namespaces",
                        "--show-labels",
                        "--no-headers",
                        "--watch-only",
                        "--show-kind",
                    ],
                    value_flags: &[
                        ("-o", None),
                        ("--output", None),
                        ("-n", None),
                        ("--namespace", None),
                        ("-l", None),
                        ("--selector", None),
                        ("--field-selector", None),
                        ("--sort-by", None),
                    ],
                    deny_flags: &[],
                    path_mode: PathMode::Unchecked,
                    bare_number_max: 0,
                }),
            ),
            (
                "describe",
                Validator::Generic(GenericSpec {
                    short_flags: "A",
                    long_flags: &["--all-namespaces", "--show-events"],
                    value_flags: &[
                        ("-n", None),
                        ("--namespace", None),
                        ("-l", None),
                        ("--selector", None),
                    ],
                    deny_flags: &[],
                    path_mode: PathMode::Unchecked,
                    bare_number_max: 0,
                }),
            ),
            (
                "version",
                Validator::Generic(GenericSpec {
                    short_flags: "",
                    long_flags: &["--client", "--short"],
                    value_flags: &[("-o", None), ("--output", None)],
                    deny_flags: &[],
                    path_mode: PathMode::None,
                    bare_number_max: 0,
                }),
            ),
            (
                "top",
                Validator::Generic(GenericSpec {
                    short_flags: "A",
                    long_flags: &["--all-namespaces", "--containers", "--no-headers"],
                    value_flags: &[
                        ("-n", None),
                        ("--namespace", None),
                        ("-l", None),
                        ("--selector", None),
                        ("--sort-by", None),
                    ],
                    deny_flags: &[],
                    path_mode: PathMode::Unchecked,
                    bare_number_max: 0,
                }),
            ),
        ],
    }),
};

// ── Subcommand dispatch: go ──
pub(super) const GO: ReadonlySpec = ReadonlySpec {
    command: "go",
    validator: Validator::Subcommand(SubcommandSpec {
        deny_args: &[],
        subcommands: &[
            ("version", Validator::Bare),
            (
                "env",
                Validator::Generic(GenericSpec {
                    short_flags: "",
                    long_flags: &["-json"],
                    value_flags: &[],
                    deny_flags: &["-w", "-u"],
                    path_mode: PathMode::Unchecked,
                    bare_number_max: 0,
                }),
            ),
        ],
    }),
};

// ── Subcommand dispatch: macOS ──
pub(super) const DISKUTIL: ReadonlySpec = ReadonlySpec {
    command: "diskutil",
    validator: Validator::Subcommand(SubcommandSpec {
        deny_args: &[],
        subcommands: &[
            (
                "list",
                Validator::Generic(GenericSpec {
                    short_flags: "",
                    long_flags: &["-plist"],
                    value_flags: &[],
                    deny_flags: &[],
                    path_mode: PathMode::Unchecked,
                    bare_number_max: 0,
                }),
            ),
            (
                "info",
                Validator::Generic(GenericSpec {
                    short_flags: "",
                    long_flags: &["-plist", "-all"],
                    value_flags: &[],
                    deny_flags: &[],
                    path_mode: PathMode::Unchecked,
                    bare_number_max: 0,
                }),
            ),
        ],
    }),
};

pub(super) const DEFAULTS: ReadonlySpec = ReadonlySpec {
    command: "defaults",
    validator: Validator::Subcommand(SubcommandSpec {
        deny_args: &[],
        subcommands: &[(
            "read",
            Validator::Generic(GenericSpec {
                short_flags: "g",
                long_flags: &["-globalDomain"],
                value_flags: &[],
                deny_flags: &[],
                path_mode: PathMode::Unchecked,
                bare_number_max: 0,
            }),
        )],
    }),
};

pub(super) const XCRUN: ReadonlySpec = ReadonlySpec {
    command: "xcrun",
    validator: Validator::Subcommand(SubcommandSpec {
        deny_args: &[],
        subcommands: &[(
            "--find",
            Validator::Generic(GenericSpec {
                short_flags: "",
                long_flags: &[],
                value_flags: &[],
                deny_flags: &[],
                path_mode: PathMode::Unchecked,
                bare_number_max: 0,
            }),
        )],
    }),
};

pub(super) const SYSTEM_PROFILER: ReadonlySpec = ReadonlySpec {
    command: "system_profiler",
    validator: Validator::Generic(GenericSpec {
        short_flags: "",
        long_flags: &["-xml", "-json", "-detailLevel"],
        value_flags: &[],
        deny_flags: &[],
        path_mode: PathMode::Unchecked,
        bare_number_max: 0,
    }),
};
