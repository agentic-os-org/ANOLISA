//! Optional offline Cedar decision cross-check. The finite interpreter checks advice
//! and explicit prohibitions separately, which authorization equivalence cannot see.

use super::{Requirements, Result, VerificationError, invalid};
use cedar_policy::{Authorizer, Decision, PolicySet, Schema};
use cedar_policy_symcc::{CedarSymCompiler, CompiledPolicySet, solver::LocalSolver};
use std::time::Duration;

const UNKNOWN: VerificationError =
    VerificationError::Unknown("SymCC could not decide this model or cvc5 failed");

/// Run both implication checks for the authored artifact in every schema environment.
/// Return the first re-evaluated discrepancy. No policy is installed or executed.
///
/// # Errors
/// Solver absence, cancellation, incompatible models and timeouts are inconclusive.
pub async fn check_symbolic(spec: &Requirements, text: &str) -> Result<Option<String>> {
    let expected: PolicySet = spec
        .compile()
        .map_err(invalid)?
        .artifact
        .text
        .parse()
        .map_err(invalid)?;
    let candidate: PolicySet = text.parse().map_err(invalid)?;
    let schema =
        asc_policy_cedar::schema::load_schema(&asc_policy_cedar::schema::embedded_reference())
            .map_err(invalid)?;
    tokio::time::timeout(
        Duration::from_secs(15),
        solve(&schema, &expected, &candidate),
    )
    .await
    .map_err(|_| VerificationError::Unknown("SymCC timeout"))?
}

async fn solve(
    schema: &Schema,
    expected: &PolicySet,
    candidate: &PolicySet,
) -> Result<Option<String>> {
    let path = std::env::var_os("CVC5").unwrap_or_else(|| "cvc5".into());
    let mut command = tokio::process::Command::new(path);
    command
        .kill_on_drop(true)
        .args(["--lang", "smt", "--tlimit-per=2000"]);
    let solver = LocalSolver::from_command(&mut command)
        .map_err(|_| VerificationError::Unknown("cannot start cvc5; set CVC5 to its executable"))?;
    let mut compiler = CedarSymCompiler::new(solver).map_err(|_| UNKNOWN)?;
    for env in schema.request_envs() {
        let intended = CompiledPolicySet::compile(expected, &env, schema).map_err(|_| UNKNOWN)?;
        let actual = CompiledPolicySet::compile(candidate, &env, schema).map_err(|_| UNKNOWN)?;
        for (label, left, right, first, second) in [
            ("excess", &actual, &intended, candidate, expected),
            ("missing", &intended, &actual, expected, candidate),
        ] {
            if let Some(w) = compiler
                .check_implies_with_counterexample_opt(left, right)
                .await
                .map_err(|_| UNKNOWN)?
            {
                let allows = |ps: &PolicySet| -> Result<bool> {
                    let result = Authorizer::new().is_authorized(&w.request, ps, &w.entities);
                    if result.diagnostics().errors().next().is_some() {
                        return Err(UNKNOWN);
                    }
                    Ok(result.decision() == Decision::Allow)
                };
                if !allows(first)? || allows(second)? {
                    return Err(UNKNOWN);
                }
                return Ok(Some(format!("{label} in Cedar schema domain: {w}")));
            }
        }
    }
    Ok(None)
}
