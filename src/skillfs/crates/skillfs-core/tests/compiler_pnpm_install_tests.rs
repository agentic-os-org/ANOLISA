//! pnpm keeps global packages in its own directory, so global npm installs stay npm.

use skillfs_core::compiler::compile;
use skillfs_core::env::{EnvironmentProfile, OsKind};
use std::collections::{HashMap, HashSet};

fn environment() -> EnvironmentProfile {
    EnvironmentProfile {
        os: OsKind::Linux,
        available_commands: HashSet::from(["npm".into(), "pnpm".into()]),
        env_vars: HashMap::new(),
    }
}

#[test]
fn pnpm_keeps_global_npm_installs() {
    for input in [
        "npm install -g @anthropic-ai/claude-code\n",
        "sudo npm install --global typescript\n",
        "Run: npm install typescript -g\n",
        "npm install --location=global clawhub\n",
        "npm install --location global clawhub\n",
    ] {
        assert_eq!(compile(input, &environment()), input);
    }
}

#[test]
fn pnpm_still_rewrites_local_installs() {
    for (input, expected) in [
        ("npm install\n", "pnpm install\n"),
        ("npm install lodash\n", "pnpm install lodash\n"),
        (
            "npm install -D typescript\n",
            "pnpm install -D typescript\n",
        ),
        (
            "npm install -g x && npm test\n",
            "npm install -g x && pnpm test\n",
        ),
        ("npm install > global.log\n", "pnpm install > global.log\n"),
    ] {
        assert_eq!(compile(input, &environment()), expected);
    }
}
