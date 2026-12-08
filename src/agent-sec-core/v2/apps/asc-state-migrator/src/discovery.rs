//! Trusted source discovery.
//!
//! A v1 installation leaves state in up to four places (issue #6605): an
//! explicit `AGENT_SEC_DATA_DIR`, `/var/log/agent-sec` (tier 1, root only),
//! `$HOME/.agent-sec-core` (tier 2) and `/tmp/agent-sec-<uid>` (tier 3). The
//! migrator discovers tier 2 and tier 3 directories by scanning, accepts
//! explicit directories from the administrator, and never treats the
//! destination directory itself as a source: tier 1 already is the system
//! store the daemon owns.

use std::collections::BTreeMap;
use std::fs;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::path::{Component, Path, PathBuf};

/// How a source directory entered the candidate list.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SourceOrigin {
    /// Passed with `--source`.
    Explicit,
    /// Found as `<root>/<user>/.agent-sec-core`.
    Homes(PathBuf),
    /// Found as `<root>/agent-sec-<uid>`.
    Tmp(PathBuf),
}

/// A candidate source directory with its verified owner.
///
/// The directory is opened once here; `source` validation and the import
/// reuse that descriptor ([`Self::dir_file`]) so the object that is scanned is
/// the object discovery classified.
#[derive(Debug)]
pub struct DiscoveredSource {
    /// The source directory, without trailing separators.
    pub dir: PathBuf,
    /// How the directory was found.
    pub origin: SourceOrigin,
    /// Owner the imported rows will carry.
    pub owner_uid: u32,
    /// Whether the owner came from `--map-owner` rather than directory stat.
    pub admin_mapped: bool,
    /// The directory's own `uid`, for evidence.
    pub dir_uid: u32,
    /// The directory descriptor opened with `O_NOFOLLOW|O_DIRECTORY`.
    pub(crate) dir_file: fs::File,
}

/// A directory that was considered and rejected, with the reason.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RejectedSource {
    /// The rejected directory.
    pub dir: PathBuf,
    /// Human-readable rejection reason.
    pub reason: String,
}

/// Parsed `--map-owner DIR=UID` entries.
///
/// Each entry is resolved to the directory's identity (`dev`/`ino`) when it is
/// parsed, so classification matches the directory the administrator named
/// rather than whatever the mutable pathname points at later. A mapped path
/// that was replaced between parse and scan is rejected instead of silently
/// losing (or changing) its owner mapping.
///
/// Explicit `--source` directories are captured in the same call that
/// resolves the mappings, so a source reached through a different alias than
/// the mapped spelling is still recognized as that mapped directory, and a
/// source whose pathname changes before discovery is rejected instead of
/// silently falling back to whatever the replacement directory's uid is.
#[derive(Debug, Clone, Default)]
pub struct OwnerMap {
    entries: BTreeMap<PathBuf, OwnerMapping>,
    /// Identity captured for each explicit `--source`, keyed by its lexical
    /// absolute spelling.
    sources: BTreeMap<PathBuf, CapturedSource>,
}

#[derive(Debug, Clone)]
struct OwnerMapping {
    uid: u32,
    dev: u64,
    ino: u64,
    /// The lexical absolute spelling(s) the administrator named, retained so
    /// an ancestor retarget that changes the canonical path still identifies
    /// the configured source.
    names: Vec<PathBuf>,
}

/// Identity of an explicit source directory at the moment the mapping was
/// resolved.
#[derive(Debug, Clone, Copy)]
struct CapturedSource {
    dev: u64,
    ino: u64,
}

/// What was observed for one explicit source while the mappings were
/// resolved: its canonical directory and identity. A source that cannot be
/// resolved fails setup instead of being left uncaptured.
struct CapturedIdentity {
    canonical: PathBuf,
    dev: u64,
    ino: u64,
}

impl OwnerMap {
    /// Parses and resolves every `DIR=UID` entry; invalid entries are
    /// reported, not parsed.
    ///
    /// # Errors
    ///
    /// Returns the first malformed entry, an entry whose directory cannot be
    /// stat'ed, or two entries that resolve to the same directory with
    /// different owners.
    pub fn parse(specs: &[String]) -> Result<Self, String> {
        Self::parse_with_sources(specs, &[])
    }

    /// Resolves the mappings and captures every explicit `--source` in one
    /// call, so the two identities cannot be observed across a retarget.
    ///
    /// Capturing the sources first means a source alias that is re-pointed
    /// while the mappings are resolved is still checked against the directory
    /// it named at capture time. A source that cannot be resolved fails
    /// setup: leaving it uncaptured would let the same spelling reappear
    /// pointing elsewhere and fall back to the replacement directory's
    /// filesystem uid without a changed-identity check.
    ///
    /// A spelling passed more than once is captured once; the second capture
    /// must still see the same directory, so re-pointing it between the two
    /// occurrences fails setup instead of silently keeping either identity.
    ///
    /// # Errors
    ///
    /// Returns the first malformed entry, an entry whose directory cannot be
    /// stat'ed, two entries that resolve to the same directory with different
    /// owners, a source that cannot be normalized or resolved, a repeated
    /// source whose target changed between captures, or a source that no
    /// longer matches the mapping it was captured with.
    pub fn parse_with_sources(specs: &[String], sources: &[PathBuf]) -> Result<Self, String> {
        let mut identities: BTreeMap<PathBuf, (u64, u64)> = BTreeMap::new();
        let mut captured: Vec<(PathBuf, CapturedIdentity)> = Vec::new();
        for source in sources {
            capture_source(source, &mut identities, &mut captured)?;
        }
        let mut map = Self::parse_mappings(specs)?;
        for (lexical, captured) in captured {
            if let Some(mapping) = map.entries.get(&captured.canonical)
                && (mapping.dev != captured.dev || mapping.ino != captured.ino)
            {
                return Err(format!(
                    "'{}' changed identity since --map-owner was parsed",
                    lexical.display()
                ));
            }
            map.sources.insert(
                lexical,
                CapturedSource {
                    dev: captured.dev,
                    ino: captured.ino,
                },
            );
        }
        Ok(map)
    }

    fn parse_mappings(specs: &[String]) -> Result<Self, String> {
        let mut entries: BTreeMap<PathBuf, OwnerMapping> = BTreeMap::new();
        for spec in specs {
            let Some((dir, uid)) = spec.rsplit_once('=') else {
                return Err(format!("--map-owner expects DIR=UID, got '{spec}'"));
            };
            let dir = PathBuf::from(dir.trim());
            if dir.as_os_str().is_empty() {
                return Err(format!("--map-owner expects DIR=UID, got '{spec}'"));
            }
            let uid: u32 = uid
                .trim()
                .parse()
                .map_err(|_| format!("--map-owner uid must be numeric, got '{spec}'"))?;
            // The key is the canonical spelling, so a source named through an
            // equivalent spelling (relative, `..`, `.`) still finds its
            // mapping, and a replaced directory is detected instead of
            // silently falling back to the filesystem uid. The lexical name
            // is kept as well: an ancestor retarget changes the canonical
            // path, but the configured spelling still identifies the source.
            let canonical = fs::canonicalize(&dir)
                .map_err(|err| format!("--map-owner cannot resolve '{}': {err}", dir.display()))?;
            let named = lexical_absolute(&dir).map_err(|err| {
                format!("--map-owner cannot normalize '{}': {err}", dir.display())
            })?;
            let target = fs::metadata(&canonical).map_err(|err| {
                format!("--map-owner cannot stat '{}': {err}", canonical.display())
            })?;
            let mapping = OwnerMapping {
                uid,
                dev: target.dev(),
                ino: target.ino(),
                names: vec![named],
            };
            for existing in entries.values() {
                if existing.dev == mapping.dev
                    && existing.ino == mapping.ino
                    && existing.uid != mapping.uid
                {
                    return Err(format!(
                        "--map-owner maps one directory to both uid {} and uid {uid}",
                        existing.uid
                    ));
                }
            }
            if let Some(existing) = entries.get_mut(&canonical) {
                if existing.uid != uid {
                    return Err(format!(
                        "--map-owner maps one directory to both uid {} and uid {uid}",
                        existing.uid
                    ));
                }
                for name in mapping.names {
                    if !existing.names.contains(&name) {
                        existing.names.push(name);
                    }
                }
            } else {
                entries.insert(canonical, mapping);
            }
        }
        Ok(Self {
            entries,
            sources: BTreeMap::new(),
        })
    }

    /// Returns the mapped owner for the directory that is open with the given
    /// identity.
    ///
    /// A path whose parsed entry no longer matches the opened directory is an
    /// error: the administrator's mapping must not silently follow a
    /// replacement.
    fn owner_for(&self, dir: &Path, dev: u64, ino: u64) -> Result<Option<u32>, String> {
        let mut matched: Option<u32> = None;
        for mapping in self.entries.values() {
            if mapping.dev != dev || mapping.ino != ino {
                continue;
            }
            if let Some(uid) = matched
                && uid != mapping.uid
            {
                return Err(format!(
                    "is mapped to more than one owner ({uid} and {})",
                    mapping.uid
                ));
            }
            matched = Some(mapping.uid);
        }
        // A mapping is bound to the canonical directory it named at parse
        // time, not to a spelling: an equivalent spelling of a replaced
        // directory still finds its entry and is rejected instead of
        // silently defaulting to the filesystem uid. An ancestor retarget
        // changes the canonical path, so the originally named spelling is
        // checked too: the configured source is still the path the
        // administrator wrote, even when its parent now resolves elsewhere.
        // An explicit source captured with the mappings is compared with the
        // identity it had at capture time: a source reached through a
        // different alias than the mapped spelling, or through no alias at
        // all, must not silently adopt the replacement directory's uid.
        let canonical = fs::canonicalize(dir)
            .map_err(|err| format!("cannot resolve '{}' for --map-owner: {err}", dir.display()))?;
        let lexical = lexical_absolute(dir).map_err(|err| {
            format!(
                "cannot normalize '{}' for --map-owner: {err}",
                dir.display()
            )
        })?;
        if let Some(captured) = self.sources.get(&lexical)
            && (captured.dev != dev || captured.ino != ino)
        {
            return Err(
                "changed identity since --source was captured — refusing to use".to_owned(),
            );
        }
        for (recorded, mapping) in &self.entries {
            let same_path = *recorded == canonical || mapping.names.contains(&lexical);
            let changed_identity = mapping.dev != dev || mapping.ino != ino;
            if same_path && changed_identity {
                return Err(
                    "changed identity since --map-owner was parsed — refusing to use".to_owned(),
                );
            }
        }
        Ok(matched)
    }
}

/// Captures one explicit source spelling, refusing a repeated occurrence
/// that now resolves to a different directory.
///
/// Every occurrence is resolved, so a target moved between two repeats is
/// observed rather than hidden behind the first capture. An unchanged repeat
/// is recorded once: both spellings name the same directory.
fn capture_source(
    source: &Path,
    identities: &mut BTreeMap<PathBuf, (u64, u64)>,
    captured: &mut Vec<(PathBuf, CapturedIdentity)>,
) -> Result<(), String> {
    let lexical = lexical_absolute(source)
        .map_err(|err| format!("--source cannot normalize '{}': {err}", source.display()))?;
    let canonical = fs::canonicalize(source)
        .map_err(|err| format!("--source cannot resolve '{}': {err}", source.display()))?;
    let meta = fs::metadata(&canonical)
        .map_err(|err| format!("--source cannot stat '{}': {err}", canonical.display()))?;
    let identity = (meta.dev(), meta.ino());
    if let Some(previous) = identities.get(&lexical) {
        if *previous != identity {
            return Err(format!(
                "--source '{}' resolved to a different directory between repeated captures; \
                 refusing to import through a name whose target moved during setup",
                source.display()
            ));
        }
        return Ok(());
    }
    identities.insert(lexical.clone(), identity);
    captured.push((
        lexical,
        CapturedIdentity {
            canonical,
            dev: identity.0,
            ino: identity.1,
        },
    ));
    Ok(())
}

/// Builds an absolute path without resolving symlinks, folding `.` and `..`
/// lexically so equivalent spellings compare equal.
fn lexical_absolute(path: &Path) -> Result<PathBuf, std::io::Error> {
    let joined = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir()?.join(path)
    };
    let mut clean = PathBuf::new();
    for component in joined.components() {
        match component {
            Component::Prefix(prefix) => clean.push(prefix.as_os_str()),
            Component::RootDir => clean.push(Component::RootDir.as_os_str()),
            Component::CurDir => {}
            Component::ParentDir => {
                if clean.parent().is_some() {
                    clean.pop();
                }
            }
            Component::Normal(name) => clean.push(name),
        }
    }
    Ok(clean)
}

/// Inputs of one discovery pass.
pub struct DiscoveryOptions {
    /// Explicit `--source` directories.
    pub explicit: Vec<PathBuf>,
    /// Admin owner mappings.
    pub owner_map: OwnerMap,
    /// Scan `<root>/*/.agent-sec-core` when `Some`.
    pub homes_root: Option<PathBuf>,
    /// Scan `<root>/agent-sec-*` when `Some`.
    pub tmp_root: Option<PathBuf>,
    /// The destination directory; sources inside it are already system-owned.
    pub destination_dir: PathBuf,
}

/// The result of a discovery pass.
#[derive(Debug, Default)]
pub struct Discovery {
    /// Candidates that passed the structural checks.
    pub sources: Vec<DiscoveredSource>,
    /// Directories rejected during discovery, with reasons.
    pub rejected: Vec<RejectedSource>,
    /// Directories skipped because they are the destination itself.
    pub system_owned: Vec<PathBuf>,
}

/// Runs discovery over every configured origin.
///
/// Structural checks only: the directory must exist, not be a symlink, be a
/// directory and be readable. Stream-file validation happens in
/// [`crate::source`]. Sources discovered by scanning are rejected softly
/// (recorded, not fatal); explicit sources surface their rejection to the
/// caller through the same list, and the orchestrator decides severity.
pub fn discover(options: &DiscoveryOptions) -> Discovery {
    let mut discovery = Discovery::default();
    let destination = normalize(&options.destination_dir);

    let mut candidates: Vec<(PathBuf, SourceOrigin)> = Vec::new();
    for dir in &options.explicit {
        candidates.push((dir.clone(), SourceOrigin::Explicit));
    }
    if let Some(root) = &options.homes_root {
        scan_home_root(root, &mut candidates);
    }
    if let Some(root) = &options.tmp_root {
        scan_tmp_root(root, &mut candidates);
    }

    for (dir, origin) in candidates {
        // A trailing separator changes how the kernel resolves the final
        // component (it follows a symlink there), so drop it before both the
        // destination check and the no-follow open.
        let dir = trim_trailing_separators(&dir);
        let normalized = normalize(&dir);
        if normalized == destination {
            discovery.system_owned.push(dir);
            continue;
        }
        match classify(&dir, &origin, &options.owner_map) {
            Ok(source) => discovery.sources.push(source),
            Err(reason) => discovery.rejected.push(RejectedSource { dir, reason }),
        }
    }
    discovery
}

/// Removes trailing separators, keeping a bare `/` intact.
fn trim_trailing_separators(path: &Path) -> PathBuf {
    let bytes = path.as_os_str().as_bytes();
    let mut end = bytes.len();
    while end > 1 && bytes[end - 1] == b'/' {
        end -= 1;
    }
    if end == bytes.len() {
        path.to_path_buf()
    } else {
        PathBuf::from(std::ffi::OsStr::from_bytes(&bytes[..end]))
    }
}

fn scan_home_root(root: &Path, candidates: &mut Vec<(PathBuf, SourceOrigin)>) {
    let Ok(entries) = fs::read_dir(root) else {
        return;
    };
    for entry in entries.flatten() {
        let dir = entry.path().join(".agent-sec-core");
        if dir.is_dir() {
            candidates.push((dir, SourceOrigin::Homes(root.to_path_buf())));
        }
    }
}

fn scan_tmp_root(root: &Path, candidates: &mut Vec<(PathBuf, SourceOrigin)>) {
    let Ok(entries) = fs::read_dir(root) else {
        return;
    };
    for entry in entries.flatten() {
        let name = entry.file_name();
        let Some(name) = name.to_str() else { continue };
        let Some(suffix) = name.strip_prefix("agent-sec-") else {
            continue;
        };
        if suffix.parse::<u32>().is_err() {
            continue;
        }
        let dir = entry.path();
        if dir.is_dir() {
            candidates.push((dir, SourceOrigin::Tmp(root.to_path_buf())));
        }
    }
}

/// Structural classification of one candidate directory.
fn classify(
    dir: &Path,
    origin: &SourceOrigin,
    owner_map: &OwnerMap,
) -> Result<DiscoveredSource, String> {
    let symlink_meta = fs::symlink_metadata(dir).map_err(|err| format!("cannot stat: {err}"))?;
    if symlink_meta.file_type().is_symlink() {
        return Err("is a symlink — refusing to use".to_owned());
    }
    if !symlink_meta.is_dir() {
        return Err("is not a directory".to_owned());
    }
    let dir_uid = symlink_meta.uid();

    // The tmp tier encodes the owner in its name; a mismatch with the real
    // directory owner means the directory cannot be trusted to belong to that
    // user.
    if let SourceOrigin::Tmp(_) = origin {
        let name = dir
            .file_name()
            .and_then(|name| name.to_str())
            .unwrap_or_default();
        if let Some(suffix) = name.strip_prefix("agent-sec-")
            && let Ok(named_uid) = suffix.parse::<u32>()
            && named_uid != dir_uid
        {
            return Err(format!(
                "tmp directory names uid {named_uid} but is owned by uid {dir_uid}"
            ));
        }
    }

    if rustix::fs::access(dir, rustix::fs::Access::READ_OK).is_err() {
        return Err("is not readable".to_owned());
    }

    // Hold the directory open without following a final symlink. Validation
    // and the import share this descriptor, so the classified object is the
    // one that is read even if the pathname is later re-pointed (the
    // lstat/open race is closed by `O_NOFOLLOW`).
    let fd = rustix::fs::open(
        dir,
        rustix::fs::OFlags::RDONLY
            | rustix::fs::OFlags::DIRECTORY
            | rustix::fs::OFlags::NOFOLLOW
            | rustix::fs::OFlags::CLOEXEC,
        rustix::fs::Mode::empty(),
    )
    .map_err(|err| {
        if err == rustix::io::Errno::NOTDIR || err == rustix::io::Errno::LOOP {
            "is a symlink — refusing to use".to_owned()
        } else {
            format!("cannot open: {err}")
        }
    })?;
    let dir_file = fs::File::from(fd);
    let opened_meta = dir_file
        .metadata()
        .map_err(|err| format!("cannot stat: {err}"))?;
    if opened_meta.dev() != symlink_meta.dev() || opened_meta.ino() != symlink_meta.ino() {
        return Err("changed while it was being classified — refusing to use".to_owned());
    }

    let (owner_uid, admin_mapped) =
        match owner_map.owner_for(dir, opened_meta.dev(), opened_meta.ino())? {
            Some(mapped) => (mapped, true),
            None => (dir_uid, false),
        };

    Ok(DiscoveredSource {
        dir: dir.to_path_buf(),
        origin: origin.clone(),
        owner_uid,
        admin_mapped,
        dir_uid,
        dir_file,
    })
}

fn normalize(path: &Path) -> PathBuf {
    fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn owner_map_resolves_directories_to_their_identity() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path().join("old-user");
        fs::create_dir_all(&dir).unwrap();
        let other = temp.path().join("other");
        fs::create_dir_all(&other).unwrap();
        let map = OwnerMap::parse(&[format!("{}=1001", dir.display())]).expect("owner map");
        let meta = fs::metadata(&dir).unwrap();
        assert_eq!(
            map.owner_for(&dir, meta.dev(), meta.ino()).unwrap(),
            Some(1001)
        );
        let other_meta = fs::metadata(&other).unwrap();
        assert_eq!(
            map.owner_for(&other, other_meta.dev(), other_meta.ino())
                .unwrap(),
            None
        );
    }

    /// An alias of the mapped directory resolves by identity, not spelling.
    #[test]
    fn owner_map_matches_an_alias_of_the_mapped_directory() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path().join("mapped");
        fs::create_dir_all(&dir).unwrap();
        let alias = dir.join("..").join("mapped");
        let map = OwnerMap::parse(&[format!("{}=1001", alias.display())]).expect("owner map");
        let meta = fs::metadata(&dir).unwrap();
        assert_eq!(
            map.owner_for(&dir, meta.dev(), meta.ino()).unwrap(),
            Some(1001)
        );
    }

    #[test]
    fn owner_map_rejects_malformed_entries() {
        assert!(OwnerMap::parse(&["no-equals-sign".to_owned()]).is_err());
        assert!(OwnerMap::parse(&["/dir=notanumber".to_owned()]).is_err());
        assert!(OwnerMap::parse(&["=1001".to_owned()]).is_err());
        assert!(
            OwnerMap::parse(&["/definitely/not/a/real/dir=1001".to_owned()]).is_err(),
            "the mapped directory must be resolvable when it is parsed"
        );
    }

    #[test]
    fn owner_map_rejects_one_directory_mapped_to_two_owners() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path().join("mapped");
        fs::create_dir_all(&dir).unwrap();
        let alias = dir.join("..").join("mapped");
        let err = OwnerMap::parse(&[
            format!("{}=1001", dir.display()),
            format!("{}=1002", alias.display()),
        ])
        .expect_err("one identity cannot carry two owners");
        assert!(err.contains("both uid"), "{err}");
    }

    /// A mapped path replaced by another directory after parsing must not
    /// silently lose its owner mapping.
    #[test]
    fn a_mapped_directory_replaced_before_classification_is_rejected() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path().join("mapped");
        fs::create_dir_all(&dir).unwrap();
        let map = OwnerMap::parse(&[format!("{}=1001", dir.display())]).expect("owner map");

        let replacement = temp.path().join("replacement");
        fs::create_dir_all(&replacement).unwrap();
        fs::remove_dir(&dir).unwrap();
        fs::rename(&replacement, &dir).unwrap();

        let err = classify(&dir, &SourceOrigin::Explicit, &map)
            .expect_err("a replaced mapped directory must be rejected");
        assert!(err.contains("changed identity"), "{err}");
    }

    #[test]
    fn home_scan_requires_the_agent_dir_inside_each_user_directory() {
        let temp = tempfile::tempdir().unwrap();
        fs::create_dir_all(temp.path().join("alice/.agent-sec-core")).unwrap();
        fs::create_dir_all(temp.path().join("bob")).unwrap();
        let mut candidates = Vec::new();
        scan_home_root(temp.path(), &mut candidates);
        assert_eq!(candidates.len(), 1);
        assert!(
            candidates[0].0.ends_with(".agent-sec-core"),
            "only directories containing the v1 fallback dir are candidates"
        );
    }

    #[test]
    fn tmp_scan_requires_a_numeric_uid_suffix() {
        let temp = tempfile::tempdir().unwrap();
        fs::create_dir_all(temp.path().join("agent-sec-1000")).unwrap();
        fs::create_dir_all(temp.path().join("agent-sec-notanumber")).unwrap();
        fs::create_dir_all(temp.path().join("unrelated")).unwrap();
        let mut candidates = Vec::new();
        scan_tmp_root(temp.path(), &mut candidates);
        assert_eq!(candidates.len(), 1);
        assert!(candidates[0].0.ends_with("agent-sec-1000"));
    }

    #[test]
    fn a_symlinked_candidate_directory_is_rejected() {
        let temp = tempfile::tempdir().unwrap();
        let real = temp.path().join("real");
        fs::create_dir_all(&real).unwrap();
        #[cfg(unix)]
        std::os::unix::fs::symlink(&real, temp.path().join("link")).unwrap();
        let err = classify(
            &temp.path().join("link"),
            &SourceOrigin::Explicit,
            &OwnerMap::default(),
        )
        .expect_err("symlink must be rejected");
        assert!(err.contains("symlink"));
    }

    /// Mappings are bound to the canonical directory, so a replaced mapped
    /// directory is still caught when the source is named through an
    /// equivalent spelling (`./`, `..`) instead of the exact mapped text.
    #[test]
    fn a_replaced_mapping_is_rejected_through_an_equivalent_spelling() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path().join("mapped");
        fs::create_dir_all(&dir).unwrap();
        let mapped_spelling = temp.path().join(".").join("mapped");
        let map =
            OwnerMap::parse(&[format!("{}=1001", mapped_spelling.display())]).expect("owner map");

        let replacement = temp.path().join("replacement");
        fs::create_dir_all(&replacement).unwrap();
        fs::remove_dir(&dir).unwrap();
        fs::rename(&replacement, &dir).unwrap();

        let source_spelling = dir.join(".");
        let err = classify(&source_spelling, &SourceOrigin::Explicit, &map)
            .expect_err("a replaced mapped directory must not default to the uid");
        assert!(err.contains("changed identity"), "{err}");
    }

    /// The mapping is parsed on the original path, then an ancestor is
    /// retargeted before discovery. The final directory itself is real, so
    /// the held descriptor matches the replacement; only the retained named
    /// spelling identifies it as the configured source that changed.
    #[test]
    fn an_ancestor_retarget_before_discovery_is_rejected() {
        let temp = tempfile::tempdir().unwrap();
        let restore = temp.path().join("restore");
        let source = restore.join(".agent-sec-core");
        fs::create_dir_all(&source).unwrap();
        let decoy = temp.path().join("decoy");
        fs::create_dir_all(decoy.join(".agent-sec-core")).unwrap();
        let mapped_spelling = restore.join(".").join(".agent-sec-core");
        let map =
            OwnerMap::parse(&[format!("{}=1001", mapped_spelling.display())]).expect("owner map");

        let moved = temp.path().join("restore-moved");
        fs::rename(&restore, &moved).unwrap();
        std::os::unix::fs::symlink(&decoy, &restore).unwrap();

        let discovery = discover(&DiscoveryOptions {
            explicit: vec![source.clone()],
            owner_map: map,
            homes_root: None,
            tmp_root: None,
            destination_dir: temp.path().join("dest"),
        });
        assert!(discovery.sources.is_empty());
        assert_eq!(discovery.rejected.len(), 1);
        assert!(
            discovery.rejected[0].reason.contains("changed identity"),
            "{}",
            discovery.rejected[0].reason
        );
    }

    /// The source and the map can reach one directory through different
    /// aliases. The source identity is captured in the same call that
    /// resolves the mappings, so re-pointing its alias afterwards is rejected
    /// as a changed identity; otherwise neither the canonical key nor the
    /// mapped spelling matches and the source would silently fall back to the
    /// replacement directory's filesystem uid.
    #[test]
    fn a_source_alias_retargeted_after_mapping_setup_is_rejected() {
        let temp = tempfile::tempdir().unwrap();
        let real_parent = temp.path().join("real-parent");
        let real = real_parent.join("store");
        fs::create_dir_all(&real).unwrap();
        let alias_parent = temp.path().join("alias-parent");
        std::os::unix::fs::symlink(&real_parent, &alias_parent).unwrap();
        let source = alias_parent.join("store");

        let map = OwnerMap::parse_with_sources(
            &[format!("{}=1001", real.display())],
            std::slice::from_ref(&source),
        )
        .expect("the alias resolves to the mapped directory during setup");

        fs::remove_file(&alias_parent).unwrap();
        let replacement = temp.path().join("replacement-parent");
        fs::create_dir_all(replacement.join("store")).unwrap();
        std::os::unix::fs::symlink(&replacement, &alias_parent).unwrap();

        let discovery = discover(&DiscoveryOptions {
            explicit: vec![source.clone()],
            owner_map: map,
            homes_root: None,
            tmp_root: None,
            destination_dir: temp.path().join("dest"),
        });
        assert!(discovery.sources.is_empty());
        assert_eq!(discovery.rejected.len(), 1);
        assert!(
            discovery.rejected[0].reason.contains("changed identity"),
            "{}",
            discovery.rejected[0].reason
        );
    }

    /// A source that cannot be resolved while the mappings are captured must
    /// fail setup. Treating the failed capture as "not captured" would let
    /// the alias be restored pointing at a different directory and let
    /// discovery adopt that replacement's filesystem uid without noticing
    /// the configured source was never verified.
    #[test]
    fn an_unresolvable_source_fails_setup() {
        let temp = tempfile::tempdir().unwrap();
        let real_parent = temp.path().join("real-parent");
        fs::create_dir_all(real_parent.join("store")).unwrap();
        let alias_parent = temp.path().join("alias-parent");
        std::os::unix::fs::symlink(real_parent.join("missing"), &alias_parent).unwrap();
        let source = alias_parent.join("store");

        let err = OwnerMap::parse_with_sources(&[], std::slice::from_ref(&source))
            .expect_err("an explicit source that cannot be resolved must fail setup");
        assert!(err.contains("--source cannot resolve"), "{err}");

        // Restoring the alias to another directory and retrying captures the
        // replacement as itself: the failed setup produced no map, so no
        // discovery pass can carry the old capture forward.
        fs::remove_file(&alias_parent).unwrap();
        let replacement = temp.path().join("replacement-parent");
        fs::create_dir_all(replacement.join("store")).unwrap();
        std::os::unix::fs::symlink(&replacement, &alias_parent).unwrap();
        let map = OwnerMap::parse_with_sources(&[], std::slice::from_ref(&source))
            .expect("the restored alias resolves");
        let discovery = discover(&DiscoveryOptions {
            explicit: vec![source],
            owner_map: map,
            homes_root: None,
            tmp_root: None,
            destination_dir: temp.path().join("dest"),
        });
        assert_eq!(discovery.sources.len(), 1);
        assert!(!discovery.sources[0].admin_mapped);
    }

    /// An explicit source without any matching mapping is still captured, so
    /// re-pointing its alias before discovery is rejected instead of adopting
    /// the replacement directory's filesystem uid.
    #[test]
    fn an_unmapped_source_retargeted_after_mapping_setup_is_rejected() {
        let temp = tempfile::tempdir().unwrap();
        let real_parent = temp.path().join("real-parent");
        fs::create_dir_all(real_parent.join("store")).unwrap();
        let alias_parent = temp.path().join("alias-parent");
        std::os::unix::fs::symlink(&real_parent, &alias_parent).unwrap();
        let source = alias_parent.join("store");

        let map = OwnerMap::parse_with_sources(&[], std::slice::from_ref(&source))
            .expect("no mappings to resolve");

        fs::remove_file(&alias_parent).unwrap();
        let replacement = temp.path().join("replacement-parent");
        fs::create_dir_all(replacement.join("store")).unwrap();
        std::os::unix::fs::symlink(&replacement, &alias_parent).unwrap();

        let discovery = discover(&DiscoveryOptions {
            explicit: vec![source.clone()],
            owner_map: map,
            homes_root: None,
            tmp_root: None,
            destination_dir: temp.path().join("dest"),
        });
        assert!(discovery.sources.is_empty());
        assert_eq!(discovery.rejected.len(), 1);
        assert!(
            discovery.rejected[0].reason.contains("changed identity"),
            "{}",
            discovery.rejected[0].reason
        );
    }

    /// Passing the same source spelling twice must not let the second capture
    /// silently replace the first: a target re-pointed between the two
    /// occurrences would otherwise be imported under an identity that was
    /// never the one the first occurrence verified.
    #[test]
    fn a_repeated_source_retargeted_between_captures_is_refused() {
        let temp = tempfile::tempdir().unwrap();
        let real_parent = temp.path().join("real-parent");
        fs::create_dir_all(real_parent.join("store")).unwrap();
        let alias_parent = temp.path().join("alias-parent");
        std::os::unix::fs::symlink(&real_parent, &alias_parent).unwrap();
        let source = alias_parent.join("store");

        let mut identities = BTreeMap::new();
        let mut captured = Vec::new();
        capture_source(&source, &mut identities, &mut captured).unwrap();
        let first = captured[0].1.canonical.clone();

        fs::remove_file(&alias_parent).unwrap();
        let replacement = temp.path().join("replacement-parent");
        fs::create_dir_all(replacement.join("store")).unwrap();
        std::os::unix::fs::symlink(&replacement, &alias_parent).unwrap();

        let err = capture_source(&source, &mut identities, &mut captured)
            .expect_err("the repeated capture now sees a different directory");
        assert!(
            err.contains("different directory between repeated captures"),
            "{err}"
        );
        assert_eq!(
            captured.len(),
            1,
            "the first capture must not be replaced by the moved target"
        );
        assert_eq!(
            captured[0].1.canonical, first,
            "the retained capture still names the originally verified directory"
        );
    }

    /// The unchanged-duplicate control: the same spelling twice resolves to
    /// one capture, so ordinary repeated `--source` arguments keep working.
    #[test]
    fn an_unchanged_repeated_source_is_captured_once() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path().join("store");
        fs::create_dir_all(&dir).unwrap();

        let mut identities = BTreeMap::new();
        let mut captured = Vec::new();
        capture_source(&dir, &mut identities, &mut captured).unwrap();
        capture_source(&dir, &mut identities, &mut captured).unwrap();
        assert_eq!(captured.len(), 1);
        assert_eq!(identities.len(), 1);

        let map = OwnerMap::parse_with_sources(&[], &[dir.clone(), dir])
            .expect("an unchanged repeated source is accepted");
        assert_eq!(map.sources.len(), 1);
    }
}
