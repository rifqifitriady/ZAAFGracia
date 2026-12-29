//! The kind of source a managed node takes its configuration from. The
//! bootstrap names it (`source`); the envelope check and the disk cache accept
//! only snapshots whose `source_id` carries the same prefix.

/// Who may publish to this node: the control plane or the Kubernetes
/// controller. Fixed for the life of the process.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum SourceKind {
    #[default]
    ControlPlane,
    Kubernetes,
}

impl SourceKind {
    /// The spelling in the bootstrap file and `/v1/status`; also the prefix
    /// of `Revision.source_id`.
    pub fn as_str(self) -> &'static str {
        match self {
            SourceKind::ControlPlane => "control-plane",
            SourceKind::Kubernetes => "kubernetes",
        }
    }

    pub fn parse(text: &str) -> Option<Self> {
        match text {
            "control-plane" => Some(SourceKind::ControlPlane),
            "kubernetes" => Some(SourceKind::Kubernetes),
            _ => None,
        }
    }

    /// `Revision.source_id` for a set published by this kind of source.
    pub fn source_id(self, deployment_set_id: &str) -> String {
        format!("{}:{deployment_set_id}", self.as_str())
    }

    /// The part of a `source_id` before the first `:`; the whole text when it
    /// has no colon.
    pub fn prefix_of(source_id: &str) -> &str {
        source_id.split_once(':').map_or(source_id, |(p, _)| p)
    }

    /// Whether `source_id` names this kind of source.
    pub fn owns(self, source_id: &str) -> bool {
        Self::prefix_of(source_id) == self.as_str()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_names_round_trip_and_default_to_the_control_plane() {
        assert_eq!(SourceKind::default(), SourceKind::ControlPlane);
        for kind in [SourceKind::ControlPlane, SourceKind::Kubernetes] {
            assert_eq!(SourceKind::parse(kind.as_str()), Some(kind));
        }
        assert_eq!(SourceKind::parse("Kubernetes"), None);
        assert_eq!(SourceKind::parse(""), None);
    }

    #[test]
    fn a_source_id_is_owned_by_its_prefix_only() {
        let id = SourceKind::Kubernetes.source_id("6f1c1b7e-2f0a-4c55-9d43-0d1f5a3b9e21");
        assert!(id.starts_with("kubernetes:"));
        assert!(SourceKind::Kubernetes.owns(&id));
        assert!(!SourceKind::ControlPlane.owns(&id));
        // A bare name has the right prefix; the envelope check then finds
        // that it is not `<kind>:<set>` and refuses it as invalid.
        assert!(SourceKind::Kubernetes.owns("kubernetes"));
        assert!(!SourceKind::Kubernetes.owns("kubernetes-x:1"));
        assert_eq!(SourceKind::prefix_of("a:b:c"), "a");
        assert_eq!(SourceKind::prefix_of("abc"), "abc");
    }
}
