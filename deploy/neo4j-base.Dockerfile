# Menhir production Neo4j image. The upstream database image is fixed by
# digest. When Debian has security fixes the image lacks, upgrade those packages
# here to exact versions (none on 2026-12-28). Publish and deploy only the scanned output digest.
FROM neo4j:2026.11.0-community@sha256:cc4a557fe6ca37e102b27f2955cacc761d5eb7429d1c7d44da85f3cf28f80fea

LABEL org.opencontainers.image.base.digest="sha256:cc4a557fe6ca37e102b27f2955cacc761d5eb7429d1c7d44da85f3cf28f80fea" \
      org.opencontainers.image.title="Menhir Neo4j 2026.11.0 release image" \
      org.opencontainers.image.vendor="Archolith"

USER neo4j
