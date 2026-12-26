//! `files.allowed_roots` (C3 spec §10.8, closes C2 review L3): node-local
//! paths a snapshot names must lie inside a root the bootstrap declares,
//! first as written (`.` and `..` resolved without touching the disk), then,
//! when the file exists, after resolving symlinks. The node identity files,
//! the bootstrap file, the node's admin socket and the cache directory are
//! refused even inside a root. A path that does not exist passes here and
//! fails later with its prepare code. Messages never name the path.

use std::path::{Component, Path, PathBuf};

use gateway_config::Problem;

use crate::bootstrap::Bootstrap;

pub const PATH_NOT_ALLOWED: &str = "PATH_NOT_ALLOWED";

/// One root: as written in the bootstrap (made absolute and normalised)
/// and, once `bootstrap::load` checked it on disk, its canonical form.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AllowedRoot {
    pub written: PathBuf,
    pub canonical: Option<PathBuf>,
}

/// `.` and `..` resolved lexically; `..` never climbs above `/`.
pub fn normalize(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    for component in path.components() {
        match component {
            Component::Prefix(_) | Component::RootDir => out.push(component.as_os_str()),
            Component::CurDir => {}
            Component::ParentDir => {
                if out.parent().is_some() {
                    out.pop();
                }
            }
            Component::Normal(name) => out.push(name),
        }
    }
    out
}

/// A path in both forms the checks compare: normalised, and canonical when
/// it exists.
struct Forms {
    lexical: PathBuf,
    canonical: Option<PathBuf>,
}

impl Forms {
    /// For the denied files and trees, which are the node's own (loaded and
    /// checked at startup): an unresolvable one only has its lexical form.
    fn of(path: &Path) -> Self {
        Self {
            lexical: normalize(path),
            canonical: std::fs::canonicalize(path).ok(),
        }
    }

    /// For a path a snapshot names. Only "does not exist" means the file is
    /// absent (it then passes here and fails later with its prepare code);
    /// any other resolution error (a symlink loop, no permission, a path
    /// that is too long, a failing disk) leaves the symlink check undone
    /// and is refused instead of being taken for "absent".
    fn of_named(path: &Path) -> std::io::Result<Self> {
        let canonical = match std::fs::canonicalize(path) {
            Ok(canonical) => Some(canonical),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => None,
            Err(error) => return Err(error),
        };
        Ok(Self {
            lexical: normalize(path),
            canonical,
        })
    }

    fn iter(&self) -> impl Iterator<Item = &PathBuf> {
        std::iter::once(&self.lexical).chain(self.canonical.as_ref())
    }
}

pub struct PathPolicy {
    roots: Vec<AllowedRoot>,
    denied_files: Vec<Forms>,
    denied_trees: Vec<Forms>,
}

impl PathPolicy {
    pub fn new(roots: Vec<AllowedRoot>, denied_files: &[&Path], denied_trees: &[&Path]) -> Self {
        Self {
            roots,
            denied_files: denied_files.iter().map(|p| Forms::of(p)).collect(),
            denied_trees: denied_trees.iter().map(|p| Forms::of(p)).collect(),
        }
    }

    /// The bootstrap's roots; the identity files, the bootstrap file, the
    /// node's own admin socket and the cache directory are denied. The admin
    /// socket is denied because the bootstrap owns it: a snapshot that names it
    /// as a plugin server socket would make the node call its own admin API.
    pub fn for_bootstrap(bootstrap: &Bootstrap) -> Self {
        Self::new(
            bootstrap.allowed_roots.clone(),
            &[
                &bootstrap.certificate_file,
                &bootstrap.private_key_file,
                &bootstrap.ca_file,
                &bootstrap.path,
                &bootstrap.admin_socket,
            ],
            &[&bootstrap.cache.directory],
        )
    }

    fn inside_lexically(&self, path: &Path) -> bool {
        self.roots.iter().any(|root| {
            path.starts_with(&root.written)
                || root.canonical.as_ref().is_some_and(|c| path.starts_with(c))
        })
    }

    fn inside_canonically(&self, path: &Path) -> bool {
        self.roots.iter().any(|root| {
            let canonical = root.canonical.as_ref().unwrap_or(&root.written);
            path.starts_with(canonical)
        })
    }

    fn denied(&self, forms: &Forms) -> bool {
        forms.iter().any(|path| {
            self.denied_files
                .iter()
                .any(|d| d.iter().any(|denied| path == denied))
                || self
                    .denied_trees
                    .iter()
                    .any(|d| d.iter().any(|denied| path.starts_with(denied)))
        })
    }

    /// Checks one absolute path named at `pointer`.
    pub fn check(&self, pointer: &str, path: &Path) -> Result<(), Problem> {
        let refuse = |message: &str| Err(Problem::new(PATH_NOT_ALLOWED, pointer, message));
        let lexical = normalize(path);
        if !self.inside_lexically(&lexical) {
            return refuse("the path is outside files.allowed_roots");
        }
        let Ok(forms) = Forms::of_named(path) else {
            return refuse("the path cannot be resolved");
        };
        if let Some(canonical) = &forms.canonical
            && !self.inside_canonically(canonical)
        {
            return refuse("the path resolves outside files.allowed_roots");
        }
        if self.denied(&forms) {
            return refuse("the path names a file the node never takes from a snapshot");
        }
        Ok(())
    }

    /// Every `(pointer, path)`; one problem per refused path.
    pub fn check_all(&self, paths: &[(String, PathBuf)]) -> Vec<Problem> {
        paths
            .iter()
            .filter_map(|(pointer, path)| self.check(pointer, path).err())
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    fn dir(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("zaaf-paths-{label}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::canonicalize(dir).unwrap()
    }

    fn root(path: &Path) -> AllowedRoot {
        AllowedRoot {
            written: path.to_path_buf(),
            canonical: std::fs::canonicalize(path).ok(),
        }
    }

    fn code(policy: &PathPolicy, path: &Path) -> Option<&'static str> {
        policy.check("/spec/x", path).err().map(|p| p.code)
    }

    #[test]
    fn normalisation_is_lexical() {
        assert_eq!(normalize(Path::new("/a/./b/../c")), PathBuf::from("/a/c"));
        assert_eq!(normalize(Path::new("/../../etc")), PathBuf::from("/etc"));
        assert_eq!(normalize(Path::new("/a/b/")), PathBuf::from("/a/b"));
    }

    #[test]
    fn paths_inside_a_root_pass_and_escapes_are_refused() {
        let base = dir("lexical");
        let tls = base.join("tls");
        std::fs::create_dir(&tls).unwrap();
        std::fs::write(tls.join("cert.pem"), b"x").unwrap();
        let policy = PathPolicy::new(vec![root(&tls)], &[], &[]);
        assert_eq!(code(&policy, &tls.join("cert.pem")), None);
        assert_eq!(
            code(&policy, &tls.join("missing.pem")),
            None,
            "checked later"
        );
        assert_eq!(code(&policy, &tls.join("../tls/cert.pem")), None);
        assert_eq!(
            code(&policy, &tls.join("../other.pem")),
            Some(PATH_NOT_ALLOWED)
        );
        assert_eq!(
            code(&policy, Path::new("/etc/passwd")),
            Some(PATH_NOT_ALLOWED)
        );
        // Component-wise: `tls-other` is not inside `tls`.
        assert_eq!(
            code(&policy, &base.join("tls-other/cert.pem")),
            Some(PATH_NOT_ALLOWED)
        );
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn a_symlink_out_of_a_root_is_refused_and_one_inside_passes() {
        let base = dir("symlink");
        let tls = base.join("tls");
        std::fs::create_dir(&tls).unwrap();
        std::fs::write(base.join("outside.pem"), b"x").unwrap();
        std::fs::write(tls.join("real.pem"), b"x").unwrap();
        symlink(base.join("outside.pem"), tls.join("escape.pem")).unwrap();
        symlink(tls.join("real.pem"), tls.join("alias.pem")).unwrap();
        let policy = PathPolicy::new(vec![root(&tls)], &[], &[]);
        let refused = policy.check(
            "/spec/listeners/0/tls/certificate_file",
            &tls.join("escape.pem"),
        );
        let problem = refused.unwrap_err();
        assert_eq!(
            (problem.code, problem.pointer.as_str()),
            (PATH_NOT_ALLOWED, "/spec/listeners/0/tls/certificate_file")
        );
        assert!(
            !problem.message.contains("outside.pem"),
            "no path in messages"
        );
        assert_eq!(code(&policy, &tls.join("alias.pem")), None);
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn a_path_that_cannot_be_resolved_is_refused_not_taken_for_absent() {
        let base = dir("unresolvable");
        let tls = base.join("tls");
        std::fs::create_dir(&tls).unwrap();
        symlink(tls.join("b.pem"), tls.join("a.pem")).unwrap();
        symlink(tls.join("a.pem"), tls.join("b.pem")).unwrap();
        let policy = PathPolicy::new(vec![root(&tls)], &[], &[]);
        let problem = policy
            .check("/spec/listeners/0/tls/certificate_file", &tls.join("a.pem"))
            .unwrap_err();
        assert_eq!(problem.code, PATH_NOT_ALLOWED);
        assert!(problem.message.contains("cannot be resolved"));
        // A dangling link and a missing file are absent: they fail at prepare.
        symlink(tls.join("gone.pem"), tls.join("dangling.pem")).unwrap();
        assert_eq!(code(&policy, &tls.join("dangling.pem")), None);
        assert_eq!(code(&policy, &tls.join("missing.pem")), None);
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn a_root_written_through_a_symlink_accepts_both_spellings() {
        let base = dir("spelling");
        std::fs::create_dir(base.join("real")).unwrap();
        std::fs::write(base.join("real/cert.pem"), b"x").unwrap();
        symlink(base.join("real"), base.join("link")).unwrap();
        let policy = PathPolicy::new(vec![root(&base.join("link"))], &[], &[]);
        assert_eq!(code(&policy, &base.join("link/cert.pem")), None);
        assert_eq!(code(&policy, &base.join("real/cert.pem")), None);
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn identity_bootstrap_and_cache_paths_are_always_refused() {
        let base = dir("denied");
        let key = base.join("node.key");
        std::fs::write(&key, b"k").unwrap();
        let cache = base.join("cache");
        std::fs::create_dir(&cache).unwrap();
        let policy = PathPolicy::new(vec![root(&base)], &[&key], &[&cache]);
        assert_eq!(code(&policy, &key), Some(PATH_NOT_ALLOWED));
        assert_eq!(
            code(&policy, &base.join("./x/../node.key")),
            Some(PATH_NOT_ALLOWED)
        );
        assert_eq!(
            code(&policy, &cache.join("snapshot.v1")),
            Some(PATH_NOT_ALLOWED)
        );
        symlink(&key, base.join("innocent.pem")).unwrap();
        assert_eq!(
            code(&policy, &base.join("innocent.pem")),
            Some(PATH_NOT_ALLOWED)
        );
        let problems = policy.check_all(&[
            ("/spec/a".into(), base.join("fine.pem")),
            ("/spec/b".into(), key.clone()),
        ]);
        assert_eq!(problems.len(), 1);
        assert_eq!(problems[0].pointer, "/spec/b");
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn the_nodes_own_admin_socket_is_refused_inside_an_allowed_root_in_every_spelling() {
        use std::os::unix::net::UnixListener;
        let base = dir("admin");
        // The denied file's canonical form is taken when the policy is built, so
        // the socket must exist by then. The node binds its admin socket before
        // it applies any snapshot (`managed::run`), which gives this order.
        let _admin = UnixListener::bind(base.join("admin.sock")).unwrap();
        std::fs::create_dir(base.join("real")).unwrap();
        symlink(base.join("admin.sock"), base.join("link.sock")).unwrap();
        symlink(&base, base.join("dirlink")).unwrap();
        let document = serde_json::json!({
            "apiVersion": "gateway.example.org/v1alpha1",
            "kind": "ManagedBootstrap",
            "control_plane": { "endpoint": "https://cp.example:8471" },
            "identity": {
                "certificate_file": base.join("node.crt"),
                "private_key_file": base.join("node.key"),
                "ca_file": base.join("ca.pem")
            },
            "admin": { "socket_path": base.join("admin.sock") },
            "telemetry": { "metrics_address": "127.0.0.1:9090" },
            "files": { "allowed_roots": [&base] }
        });
        let bootstrap = crate::bootstrap::parse(
            &serde_json::to_vec(&document).unwrap(),
            base.join("bootstrap.json"),
        )
        .unwrap_or_else(|_| panic!("the bootstrap document must parse"));
        let policy = PathPolicy::for_bootstrap(&bootstrap);
        for spelling in [
            base.join("admin.sock"),
            base.join("admin.sock/"),
            base.join("./real/../admin.sock"),
            base.join("link.sock"),
            base.join("dirlink/admin.sock"),
        ] {
            assert_eq!(
                code(&policy, &spelling),
                Some(PATH_NOT_ALLOWED),
                "{spelling:?}"
            );
        }
        assert_eq!(code(&policy, &base.join("plugins.sock")), None);
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn a_relative_admin_socket_in_the_bootstrap_is_still_denied() {
        use std::os::unix::net::UnixListener;
        // The bootstrap schema does not require an absolute admin path. A relative
        // one resolves against the working directory when bound, so the denied
        // file's canonical form is absolute and an absolute spelling is refused.
        let base = dir("admin-relative");
        let cwd = std::env::current_dir().unwrap();
        let relative = PathBuf::from(format!("zaaf-admin-rel-{}.sock", std::process::id()));
        let absolute = cwd.join(&relative);
        let _ = std::fs::remove_file(&absolute);
        let _admin = UnixListener::bind(&relative).unwrap();
        let document = serde_json::json!({
            "apiVersion": "gateway.example.org/v1alpha1",
            "kind": "ManagedBootstrap",
            "control_plane": { "endpoint": "https://cp.example:8471" },
            "identity": {
                "certificate_file": base.join("node.crt"),
                "private_key_file": base.join("node.key"),
                "ca_file": base.join("ca.pem")
            },
            "admin": { "socket_path": relative },
            "telemetry": { "metrics_address": "127.0.0.1:9090" },
            "files": { "allowed_roots": [&base, &cwd] }
        });
        let bootstrap = crate::bootstrap::parse(
            &serde_json::to_vec(&document).unwrap(),
            base.join("bootstrap.json"),
        )
        .unwrap_or_else(|_| panic!("the bootstrap document must parse"));
        let policy = PathPolicy::for_bootstrap(&bootstrap);
        // Clean up before asserting, so a failing run leaves nothing in the tree.
        let refused = code(&policy, &absolute);
        std::fs::remove_file(&absolute).unwrap();
        std::fs::remove_dir_all(base).unwrap();
        assert_eq!(refused, Some(PATH_NOT_ALLOWED));
    }
}
