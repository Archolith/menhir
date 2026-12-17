## 2026-12-17 - Fix: harden recall oracle intent and artifact roles (S3 C9)

- Label former evidence in verify-currentness recall without boosting it or relaxing current-truth guards. Intent roles marked penalize or ignore get no ranking lift.
- Keep scalar expiry on its recorded world-time end, preserve existing View metadata, and classify recall intent once per oracle query snapshot.
- Normalize optional oracle metadata and recognize repository-relative plan/test anchors without losing linked WorkArtifact roles.
