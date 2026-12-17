//! Read-only Linux dependencies shared by launch preparation and plan review.

/// Canonical directory roots available to a standard Linux shell.
pub const SYSTEM_DIRS: &[&str] = &[
    "/bin",
    "/usr/bin",
    "/lib",
    "/usr/lib",
    "/lib64",
    "/usr/lib64",
];
/// Resolver inputs needed only when the process tree can use the network.
pub const RESOLVER_FILES: &[&str] = &[
    "/etc/hosts",
    "/etc/host.conf",
    "/etc/nsswitch.conf",
    "/etc/resolv.conf",
];

/// Dynamic loader cache used by the shell and its subprocesses.
pub const LOADER_CACHE: &str = "/etc/ld.so.cache";
