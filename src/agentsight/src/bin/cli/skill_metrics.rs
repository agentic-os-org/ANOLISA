//! Skill Metrics subcommand — compute and display skill usage metrics.
//!
//! # Overview
//!
//! This subcommand provides CLI access to skill metrics computed from
//! GenAI events stored in the AgentSight SQLite database. Metrics are
//! computed on-demand from raw event data.
//!
//! # Examples
//!
//! ```bash
//! # Show all skill metrics for the last 7 days
//! agentsight skill-metrics all --last 168
//!
//! # Show skill load counts
//! agentsight skill-metrics loads --last 24
//!
//! # Show skill hotness ranking (JSON output)
//! agentsight skill-metrics hotness --last 168 --json
//!
//! # Filter by agent
//! agentsight skill-metrics all --last 168 --agent Cosh
//! ```

use std::collections::BTreeMap;

use agentsight::database::{DatabaseCoverage, DatabaseId, DatabaseManager};
use agentsight::skill_metrics::{MetricOptions, compute_skill_metrics};
use agentsight::storage::sqlite::GenAISqliteStore;
use structopt::StructOpt;

use super::hours_ago_ns;

/// Compute and display skill usage metrics from GenAI event data.
///
/// Metrics are computed on-demand by scanning genai_events within the
/// specified time range. Available metrics include download count, load count,
/// usage ratio, distribution, hotness ranking, frequency, intervals,
/// co-occurrence, and cross-agent overlap.
#[derive(Debug, StructOpt, Clone)]
pub struct SkillMetricsCommand {
    #[structopt(subcommand)]
    pub action: SkillMetricsAction,
}

#[derive(Debug, StructOpt, Clone)]
pub enum SkillMetricsAction {
    /// Compute all skill metrics.
    All {
        /// Query last N hours (default: 168 = 7 days)
        #[structopt(long, default_value = "168")]
        last: u64,

        /// Filter by agent name
        #[structopt(long)]
        agent: Option<String>,

        /// Output as JSON
        #[structopt(long)]
        json: bool,

        /// Override database path
        #[structopt(long)]
        db: Option<String>,

        /// Bucket the hotness trend by day or week (default: week)
        #[structopt(long, possible_values = GRANULARITY_VALUES)]
        granularity: Option<String>,
    },

    /// Show skill download tracking (first appearance in available_skills).
    Downloads {
        #[structopt(long, default_value = "168")]
        last: u64,
        #[structopt(long)]
        agent: Option<String>,
        #[structopt(long)]
        json: bool,
        #[structopt(long)]
        db: Option<String>,
    },

    /// Show skill load counts (SKILL.md reads via tool_calls).
    Loads {
        #[structopt(long, default_value = "168")]
        last: u64,
        #[structopt(long)]
        agent: Option<String>,
        #[structopt(long)]
        json: bool,
        #[structopt(long)]
        db: Option<String>,
    },

    /// Show skill usage ratio (tasks with/without skills).
    UsageRatio {
        #[structopt(long, default_value = "168")]
        last: u64,
        #[structopt(long)]
        agent: Option<String>,
        #[structopt(long)]
        json: bool,
        #[structopt(long)]
        db: Option<String>,
    },

    /// Show per-task skill count distribution.
    Distribution {
        #[structopt(long, default_value = "168")]
        last: u64,
        #[structopt(long)]
        agent: Option<String>,
        #[structopt(long)]
        json: bool,
        #[structopt(long)]
        db: Option<String>,
    },

    /// Show skill hotness ranking by week.
    Hotness {
        #[structopt(long, default_value = "168")]
        last: u64,
        #[structopt(long)]
        agent: Option<String>,
        #[structopt(long)]
        json: bool,
        #[structopt(long)]
        db: Option<String>,

        /// Bucket the ranking by day or week (default: week)
        #[structopt(long, possible_values = GRANULARITY_VALUES)]
        granularity: Option<String>,
    },
}

/// Bucket widths the hotness trend can be cut by.
///
/// The same closed set `GET /api/skill-metrics` validates against, so a typo
/// is refused instead of silently served as weekly buckets that look valid.
const GRANULARITY_VALUES: &[&str] = &["day", "week"];

/// Map a validated `--granularity` value onto the computation's bucket width.
///
/// `structopt` restricts the value to [`GRANULARITY_VALUES`] and the default
/// stays [`MetricOptions::all`]'s weekly width, so an absent flag is not a
/// behaviour change: only an explicit `day` cuts daily buckets.
fn parse_granularity(raw: &str) -> agentsight::skill_metrics::HotnessGranularity {
    match raw {
        "day" => agentsight::skill_metrics::HotnessGranularity::Day,
        _ => agentsight::skill_metrics::HotnessGranularity::Week,
    }
}

impl SkillMetricsCommand {
    pub fn execute(&self) {
        if let Err(e) = self.run() {
            eprintln!("Error: {e}");
            std::process::exit(1);
        }
    }

    fn run(&self) -> Result<(), Box<dyn std::error::Error>> {
        let (last, agent, json, db, mut options, granularity) = match &self.action {
            SkillMetricsAction::All {
                last,
                agent,
                json,
                db,
                granularity,
            } => (
                *last,
                agent.as_deref(),
                *json,
                db.as_deref(),
                MetricOptions::all(),
                granularity.as_deref(),
            ),
            // No hotness trend on this subcommand, so it declares no
            // `--granularity`: the flag is not advertised where it would have
            // to be refused.
            SkillMetricsAction::Downloads {
                last,
                agent,
                json,
                db,
            } => (
                *last,
                agent.as_deref(),
                *json,
                db.as_deref(),
                MetricOptions {
                    downloads: true,
                    ..Default::default()
                },
                None,
            ),
            // No hotness trend on this subcommand, so it declares no
            // `--granularity`: the flag is not advertised where it would have
            // to be refused.
            SkillMetricsAction::Loads {
                last,
                agent,
                json,
                db,
            } => (
                *last,
                agent.as_deref(),
                *json,
                db.as_deref(),
                MetricOptions {
                    loads: true,
                    ..Default::default()
                },
                None,
            ),
            // No hotness trend on this subcommand, so it declares no
            // `--granularity`: the flag is not advertised where it would have
            // to be refused.
            SkillMetricsAction::UsageRatio {
                last,
                agent,
                json,
                db,
            } => (
                *last,
                agent.as_deref(),
                *json,
                db.as_deref(),
                MetricOptions {
                    usage_ratio: true,
                    ..Default::default()
                },
                None,
            ),
            // No hotness trend on this subcommand, so it declares no
            // `--granularity`: the flag is not advertised where it would have
            // to be refused.
            SkillMetricsAction::Distribution {
                last,
                agent,
                json,
                db,
            } => (
                *last,
                agent.as_deref(),
                *json,
                db.as_deref(),
                MetricOptions {
                    distribution: true,
                    ..Default::default()
                },
                None,
            ),
            SkillMetricsAction::Hotness {
                last,
                agent,
                json,
                db,
                granularity,
            } => (
                *last,
                agent.as_deref(),
                *json,
                db.as_deref(),
                MetricOptions {
                    hotness: true,
                    ..Default::default()
                },
                granularity.as_deref(),
            ),
        };

        if let Some(granularity) = granularity {
            options.hotness_granularity = parse_granularity(granularity);
        }

        // Resolve database path
        let db_path = match db {
            Some(p) => std::path::PathBuf::from(p),
            None => GenAISqliteStore::default_path(),
        };

        // Check the path before opening it, like the sibling query commands:
        // without this, a directory answers "SQLite database does not exist"
        // for a path that exists.
        if let Err(error) = agentsight::check_data_file(&db_path) {
            eprintln!("{error}");
            std::process::exit(1);
        }

        // Open store
        let store = DatabaseManager::open_query(
            DatabaseId::GenAi,
            &db_path,
            DatabaseCoverage::Full,
            GenAISqliteStore::open_read_only_existing,
        )?;

        // Compute time range
        let start_ns = hours_ago_ns(last) as i64;
        let end_ns = hours_ago_ns(0) as i64;

        // Query events
        let events = agentsight::skill_metrics::query::get_events_in_time_range(
            &store, start_ns, end_ns, agent,
        )?;

        // `--json` answers with the report on every range, including one with
        // no events: a machine caller reads `event_count`, and it cannot be
        // asked to tell a bare notice object apart from a report. The human
        // mode keeps the notice.
        if events.is_empty() && !json {
            eprintln!("No events found in the last {last} hours.");
            return Ok(());
        }

        // Compute metrics
        let report = compute_skill_metrics(&events, &options);

        if json {
            println!("{}", serde_json::to_string_pretty(&report)?);
        } else {
            print_report(&report, &options);
        }

        Ok(())
    }
}

// --- Human-readable output ---

fn print_report(report: &agentsight::skill_metrics::SkillMetricsReport, options: &MetricOptions) {
    println!("=== Skill Metrics Report ===");
    println!("Computed at: {}", report.computed_at);
    println!("Events analyzed: {}", report.event_count);
    println!();

    if options.downloads
        && let Some(ref d) = report.downloads
    {
        println!("--- Skill Downloads ---");
        if d.downloads.is_empty() {
            println!("  (no downloads detected)");
        } else {
            println!("  {:30} {:>12} {:>10}", "Skill", "First Seen", "Sessions");
            for (name, info) in sorted_downloads(&d.downloads) {
                println!(
                    "  {:30} {:>12} {:>10}",
                    name,
                    format_timestamp_ns(info.first_seen_timestamp_ns),
                    info.total_sessions
                );
            }
        }
        println!();
    }

    if options.loads
        && let Some(ref l) = report.loads
    {
        println!("--- Skill Load Counts ---");
        println!("  Total loads: {}", l.total_loads);
        if !l.loads.is_empty() {
            println!("  {:30} {:>8}", "Skill", "Count");
            for (name, count) in sorted_loads(&l.loads) {
                println!("  {name:30} {count:>8}");
            }
        }
        println!();
    }

    if options.usage_ratio
        && let Some(ref u) = report.usage_ratio
    {
        println!("--- Skill Usage Ratio ---");
        println!("  Ratio: {:.1}%", u.ratio * 100.0);
        println!("  Sessions with skill: {}", u.with_skill_count);
        println!("  Sessions without skill: {}", u.without_skill_count);
        println!("  Total sessions: {}", u.total_sessions);
        println!();
    }

    if options.distribution
        && let Some(ref d) = report.distribution
    {
        println!("--- Per-task Skill Count Distribution ---");
        println!(
            "  Min: {}, Max: {}, Mean: {:.1}, Median: {:.1}, P90: {:.1}",
            d.min, d.max, d.mean, d.median, d.p90
        );
        println!(
            "  Histogram: [0]={} [1]={} [2]={} [3]={} [4]={} [5+]={}",
            d.histogram[0],
            d.histogram[1],
            d.histogram[2],
            d.histogram[3],
            d.histogram[4],
            d.histogram[5]
        );
        println!();
    }

    if options.hotness
        && let Some(ref h) = report.hotness
    {
        println!("--- Skill Hotness Ranking ---");
        if h.rankings.is_empty() {
            println!("  (no data)");
        } else {
            println!(
                "  {:>4} {:30} {:>8} {:>8}",
                "Rank", "Skill", "Loads", "Delta"
            );
            for entry in &h.rankings {
                let delta = entry
                    .rank_delta
                    .map(|d| format!("{d:+}"))
                    .unwrap_or_else(|| "-".to_string());
                println!(
                    "  {:>4} {:30} {:>8} {:>8}",
                    entry.total_rank, entry.skill_name, entry.total_loads, delta
                );
            }
        }
        println!();
    }
}

fn format_timestamp_ns(ns: i64) -> String {
    let secs = ns / 1_000_000_000;
    let dt = chrono::DateTime::from_timestamp(secs, 0)
        .unwrap_or_default()
        .naive_utc();
    dt.format("%m-%d %H:%M").to_string()
}

/// Table order for the downloads view.
///
/// Sessions desc, name asc for ties: the map iterates in an order that is
/// randomized per process, so the table used to differ between two runs over
/// the same report. `9dd52fe12` / `947a9bde2` applied the same rule to the
/// other aggregate views.
fn sorted_downloads(
    downloads: &BTreeMap<String, agentsight::skill_metrics::types::SkillFirstSeen>,
) -> Vec<(&String, &agentsight::skill_metrics::types::SkillFirstSeen)> {
    let mut sorted: Vec<_> = downloads.iter().collect();
    sorted.sort_by(|a, b| {
        b.1.total_sessions
            .cmp(&a.1.total_sessions)
            .then_with(|| a.0.cmp(b.0))
    });
    sorted
}

/// Table order for the loads view: count desc, name asc for count ties.
fn sorted_loads(loads: &BTreeMap<String, u64>) -> Vec<(&String, &u64)> {
    let mut sorted: Vec<_> = loads.iter().collect();
    sorted.sort_by(|a, b| b.1.cmp(a.1).then_with(|| a.0.cmp(b.0)));
    sorted
}

#[cfg(test)]
mod tests {
    use super::*;
    use agentsight::skill_metrics::types::SkillFirstSeen;
    use std::collections::BTreeMap;

    fn download(sessions: u64) -> SkillFirstSeen {
        SkillFirstSeen {
            first_seen_session_id: "s".to_string(),
            first_seen_timestamp_ns: 0,
            total_sessions: sessions,
        }
    }

    /// Six skills loaded the same number of times: a count-only sort leaves
    /// the rows in HashMap order, which is randomized per process, so two
    /// runs over one report printed different tables.
    #[test]
    fn tied_load_counts_are_ordered_by_name() {
        let loads: BTreeMap<String, u64> =
            (0..6).map(|index| (format!("skill-{index}"), 1)).collect();

        for _ in 0..16 {
            let names: Vec<&str> = sorted_loads(&loads)
                .into_iter()
                .map(|(name, _)| name.as_str())
                .collect();
            let mut expected: Vec<&str> = names.clone();
            expected.sort();
            assert_eq!(names, expected, "count ties must be broken by name");
        }
    }

    /// The downloads table used to print in map order, so every run could
    /// differ; sessions desc, name asc for ties.
    #[test]
    fn downloads_are_ordered_by_sessions_then_name() {
        let mut downloads: BTreeMap<String, SkillFirstSeen> = BTreeMap::new();
        downloads.insert("zeta".to_string(), download(3));
        downloads.insert("alpha".to_string(), download(3));
        downloads.insert("beta".to_string(), download(5));

        for _ in 0..16 {
            let names: Vec<&str> = sorted_downloads(&downloads)
                .into_iter()
                .map(|(name, _)| name.as_str())
                .collect();
            assert_eq!(
                names,
                vec!["beta", "alpha", "zeta"],
                "sessions desc, name asc for ties"
            );
        }
    }
}
