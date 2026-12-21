#!/usr/bin/env python3
"""Build, seal, verify, and publish one release-labelled Menhir image."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import date, datetime, timezone
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Any, Sequence

SHA256_RE = re.compile(r"[0-9a-f]{64}")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+-[0-9]+")
PUSH_DIGEST_RE = re.compile(r"digest:\s+(sha256:[0-9a-f]{64})")
REMOTE_DIGEST_RE = re.compile(r"(?m)^Digest:\s+(sha256:[0-9a-f]{64})\s*$")
LABELS = {
    "commit": "org.opencontainers.image.revision",
    "version": "org.opencontainers.image.version",
    "wheel_manifest_sha256": "org.archolith.menhir.wheel-manifest.sha256",
    "oauth_wheel_sha256": "org.archolith.oauth.wheel.sha256",
}
EVIDENCE_FILES = {
    "sbom": "release-image-evidence/sbom.syft.json",
    "vulnerability_scan": "release-image-evidence/scan.grype.json",
}
SCANNER_REPOSITORIES = {
    "syft": frozenset({"anchore/syft", "docker.io/anchore/syft"}),
    "grype": frozenset({"anchore/grype", "docker.io/anchore/grype"}),
}
SEVERITIES = ("Unknown", "Negligible", "Low", "Medium", "High", "Critical")
# Temporary exceptions to the "no Critical findings" policy (#1586), keyed by the exact
# (CVE, package type, package, version). Each is valid through its expiry date (UTC). Adding or
# extending one is a security policy decision for the repository owner.
_NO_MODULE_LOAD = (
    "The vulnerable Perl module Module::Load is not in the Python base image, and Debian has no fix."
)
ACCEPTED_CRITICAL_FINDINGS: dict[tuple[str, str, str, str], tuple[date, str]] = {
    ("CVE-2026-151128", "deb", "perl-base", "5.40.1-6+deb13u1"): (date(2027, 1, 20), _NO_MODULE_LOAD),
    ("CVE-2026-151129", "deb", "perl-base", "5.40.1-6+deb13u1"): (date(2027, 1, 20), _NO_MODULE_LOAD),
}
MAX_NAMED_FINDINGS = 10
MAX_EVIDENCE_BYTES = 256 * 1024 * 1024
CANONICAL_SOURCE_REPOSITORY = "Archolith/menhir"
MAX_FAILURE_DETAIL_CHARS = 1000
CREDENTIAL_RE = re.compile(
    r"(?i)\b(?:bearer|basic)\s+\S+|\bgh[pousr]_\w+|\bgithub_pat_\w+|\beyJ[\w-]+\.[\w.-]+"
)


class BuildImageError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def oauth_wheel_sha256(wheelhouse: Path) -> str:
    manifest = wheelhouse / "SHA256SUMS"
    if not manifest.is_file() or manifest.is_symlink():
        raise BuildImageError(f"wheel manifest is missing or unsafe: {manifest}")
    matches: list[str] = []
    manifested: set[str] = set()
    for number, raw in enumerate(manifest.read_text(encoding="ascii").splitlines(), 1):
        parts = raw.split(maxsplit=1)
        if len(parts) != 2 or SHA256_RE.fullmatch(parts[0]) is None:
            raise BuildImageError(f"malformed SHA256SUMS line {number}")
        relative = parts[1].lstrip("* ")
        if "/" in relative or "\\" in relative or relative in {"", ".", ".."}:
            raise BuildImageError(f"unsafe wheel path on SHA256SUMS line {number}")
        if relative in manifested:
            raise BuildImageError(f"duplicate wheel manifest entry: {relative}")
        manifested.add(relative)
        wheel = wheelhouse / relative
        if not wheel.is_file() or wheel.is_symlink():
            raise BuildImageError(f"manifest wheel is missing or unsafe: {relative}")
        actual = sha256_file(wheel)
        if actual != parts[0]:
            raise BuildImageError(f"wheel digest mismatch: {relative}")
        normalized = relative.lower().replace("-", "_")
        if normalized.startswith("archolith_oauth_") and normalized.endswith(".whl"):
            matches.append(actual)
    actual = set()
    for entry in wheelhouse.iterdir():
        if entry.name == "SHA256SUMS":
            continue
        if entry.is_symlink() or not entry.is_file() or entry.suffix != ".whl":
            raise BuildImageError(f"unexpected or unsafe wheelhouse entry: {entry.name}")
        actual.add(entry.name)
    if actual != manifested:
        raise BuildImageError(
            "wheel manifest closure mismatch: "
            f"missing={sorted(manifested - actual)}, extra={sorted(actual - manifested)}"
        )
    if len(matches) != 1:
        raise BuildImageError("wheelhouse must contain exactly one archolith_oauth wheel")
    return matches[0]


def git_commit(repo: Path, *, allow_untracked: bool = False) -> str:
    for args, label in [(["diff", "--quiet"], "tracked worktree"),
                        (["diff", "--cached", "--quiet"], "index")]:
        result = subprocess.run(["git", "-C", str(repo), *args], check=False)
        if result.returncode != 0:
            raise BuildImageError(f"Git {label} is not clean")
    if not allow_untracked:
        result = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain=v1", "--untracked-files=all"],
            check=True, capture_output=True, text=True,
        )
        if result.stdout:
            raise BuildImageError("Git worktree contains untracked files")
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True,
    )
    commit = result.stdout.strip()
    if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise BuildImageError("Git HEAD is not a full commit digest")
    return commit


def git_source_date_epoch(repo: Path, commit: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "show", "-s", "--format=%ct", commit],
        check=True, capture_output=True, text=True,
    )
    value = result.stdout.strip()
    if re.fullmatch(r"[1-9][0-9]{8,}", value) is None:
        raise BuildImageError("Git commit timestamp is malformed")
    return value


def _repository_relative(repo: Path, path: Path, label: str) -> Path:
    try:
        relative = path.resolve(strict=True).relative_to(repo.resolve(strict=True))
    except (OSError, ValueError) as exc:
        raise BuildImageError(f"{label} must be inside the repository") from exc
    if not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
        raise BuildImageError(f"{label} is not a canonical repository path")
    return relative


@contextmanager
def committed_build_context(
    repo: Path, commit: str, dockerfile: Path, wheelhouse: Path,
):
    """Yield a Docker context made from the commit plus the verified wheelhouse."""
    dockerfile_relative = _repository_relative(repo, dockerfile, "Dockerfile")
    wheelhouse_relative = _repository_relative(repo, wheelhouse, "wheelhouse")
    oauth_wheel_sha256(wheelhouse)
    with tempfile.TemporaryDirectory(prefix="menhir-release-context-") as temporary:
        root = Path(temporary)
        archive_path = root / "source.tar"
        context = root / "context"
        context.mkdir()
        subprocess.run(
            ["git", "-C", str(repo), "archive", "--format=tar", "--output",
             str(archive_path), commit],
            check=True,
        )
        with tarfile.open(archive_path, mode="r:") as archive:
            archive.extractall(context, filter="data")
        staged_wheelhouse = context / wheelhouse_relative
        if staged_wheelhouse.exists() or staged_wheelhouse.is_symlink():
            raise BuildImageError("committed source unexpectedly contains deploy/wheelhouse")
        staged_wheelhouse.mkdir(parents=True)
        for entry in wheelhouse.iterdir():
            shutil.copyfile(entry, staged_wheelhouse / entry.name, follow_symlinks=False)
        oauth_wheel_sha256(staged_wheelhouse)
        staged_dockerfile = context / dockerfile_relative
        if not staged_dockerfile.is_file() or staged_dockerfile.is_symlink():
            raise BuildImageError("committed Dockerfile is missing or unsafe")
        yield context, staged_dockerfile


def build_command(*, repo: Path, dockerfile: Path, image_tag: str, python_base: str,
                  commit: str, version: str, wheel_manifest: str,
                  oauth_wheel: str, source_date_epoch: str) -> list[str]:
    return [
        "docker", "build", "--file", str(dockerfile),
        "--network", "none", "--pull=false", "--no-cache",
        "--platform", "linux/amd64", "--provenance=false", "--sbom=false",
        "--build-arg", f"PYTHON_BASE={python_base}",
        "--build-arg", f"SOURCE_DATE_EPOCH={source_date_epoch}",
        "--build-arg", f"RELEASE_COMMIT={commit}",
        "--build-arg", f"RELEASE_VERSION={version}",
        "--build-arg", f"WHEEL_MANIFEST_SHA256={wheel_manifest}",
        "--build-arg", f"OAUTH_WHEEL_SHA256={oauth_wheel}",
        "--tag", image_tag, str(repo),
    ]


def inspect_image(image_tag: str, expected: dict[str, str]) -> tuple[str, dict[str, str], str]:
    result = subprocess.run(
        ["docker", "image", "inspect", image_tag],
        check=True, capture_output=True, text=True,
    )
    rows = json.loads(result.stdout)
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise BuildImageError("docker image inspect returned an unexpected shape")
    image_id = rows[0].get("Id")
    config = rows[0].get("Config")
    if not isinstance(image_id, str) or DIGEST_RE.fullmatch(image_id) is None:
        raise BuildImageError("built image ID is missing or malformed")
    if not isinstance(config, dict):
        raise BuildImageError("built image config is missing")
    labels = config.get("Labels") or {}
    if not isinstance(labels, dict):
        raise BuildImageError("built image labels are malformed")
    actual = {name: labels.get(label) for name, label in LABELS.items()}
    if actual != expected:
        raise BuildImageError(f"built image labels do not match derived inputs: {actual!r}")
    return image_id, actual, canonical_sha256(config)


def canonical_sha256(config: dict[str, Any]) -> str:
    encoded = json.dumps(
        config, ensure_ascii=True, separators=(",", ":"), sort_keys=True,
    ).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def _validate_scanner_image(value: Any, scanner: str) -> str:
    if not isinstance(value, str):
        raise BuildImageError(f"{scanner} scanner image is required")
    repository, separator, digest = value.rpartition("@")
    if (not separator or repository not in SCANNER_REPOSITORIES[scanner]
            or DIGEST_RE.fullmatch(digest) is None):
        raise BuildImageError(
            f"{scanner} scanner must use its official image pinned by SHA-256 digest"
        )
    return value


def _scanner_descriptor(document: dict[str, Any], scanner: str) -> str:
    descriptor = document.get("descriptor")
    if not isinstance(descriptor, dict):
        raise BuildImageError(f"{scanner} report descriptor is missing")
    name = descriptor.get("name")
    version = descriptor.get("version")
    if not isinstance(name, str) or name.lower() != scanner:
        raise BuildImageError(f"{scanner} report names an unexpected scanner")
    if not isinstance(version, str) or not version or len(version) > 128:
        raise BuildImageError(f"{scanner} report version is missing or malformed")
    return version


def _scanner_source_image_id(
    document: dict[str, Any], scanner: str, expected_image_id: str,
    candidate_config_digest: str | None = None,
) -> str:
    """The candidate identity the report names, or raise.

    The classic image store's image ID is the config digest, which scanners report. The
    containerd store's image ID is the manifest digest, which they do not (#615); then the
    report must name ``candidate_config_digest``, the config of that exact manifest in the
    hash-pinned archive (see :func:`archive_config_for_manifest`)."""
    source = document.get("source")
    if not isinstance(source, dict) or source.get("type") != "image":
        raise BuildImageError(f"{scanner} report source is not a container image")
    candidates: list[Any] = []
    for field in ("metadata", "target"):
        nested = source.get(field)
        if isinstance(nested, dict):
            candidates.extend((nested.get("id"), nested.get("imageID")))
    candidates.extend((source.get("imageID"), source.get("id")))
    image_ids = {
        value for value in candidates
        if isinstance(value, str) and DIGEST_RE.fullmatch(value) is not None
    }
    for accepted in (expected_image_id, candidate_config_digest):
        if accepted is not None and accepted in image_ids:
            return accepted
    raise BuildImageError(
        f"{scanner} report does not identify the expected candidate image: expected "
        f"{expected_image_id} (candidate config {candidate_config_digest or 'none'}), "
        f"report names {sorted(image_ids) or 'no digest'}"
    )


def _parse_report(raw: bytes, scanner: str) -> dict[str, Any]:
    if not raw or len(raw) > MAX_EVIDENCE_BYTES:
        raise BuildImageError(f"{scanner} report is empty or too large")
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BuildImageError(f"{scanner} report is not valid UTF-8 JSON") from exc
    if not isinstance(document, dict):
        raise BuildImageError(f"{scanner} report must contain a JSON object")
    return document


def validate_sbom(
    raw: bytes, expected_image_id: str, candidate_config_digest: str | None = None,
) -> dict[str, Any]:
    document = _parse_report(raw, "syft")
    version = _scanner_descriptor(document, "syft")
    source_image_id = _scanner_source_image_id(
        document, "syft", expected_image_id, candidate_config_digest,
    )
    artifacts = document.get("artifacts")
    relationships = document.get("artifactRelationships")
    schema = document.get("schema")
    if (not isinstance(artifacts, list) or not isinstance(relationships, list)
            or not isinstance(schema, dict)):
        raise BuildImageError("Syft SBOM structure is malformed")
    if not artifacts:
        raise BuildImageError("Syft SBOM contains no packages")
    schema_url = schema.get("url")
    if (not isinstance(schema.get("version"), str)
            or not isinstance(schema_url, str)
            or "anchore/syft" not in schema_url):
        raise BuildImageError("Syft SBOM schema identity is missing")
    return {
        "format": "syft-json",
        "scanner_version": version,
        "source_image_id": source_image_id,
        "package_count": len(artifacts),
    }


def _utc_today() -> date:
    return datetime.now(timezone.utc).date()


def _finding_identity(match: dict[str, Any]) -> tuple[str, str, str, str]:
    """The (CVE, package type, package, version) of a Grype match, "unknown" where absent."""
    artifact = match.get("artifact")
    if not isinstance(artifact, dict):
        artifact = {}
    values = (
        match["vulnerability"].get("id"),
        artifact.get("type"),
        artifact.get("name"),
        artifact.get("version"),
    )
    cve, kind, name, version = (
        value if isinstance(value, str) and value else "unknown" for value in values
    )
    return cve, kind, name, version


def validate_vulnerability_scan(
    raw: bytes, expected_image_id: str, candidate_config_digest: str | None = None,
) -> dict[str, Any]:
    document = _parse_report(raw, "grype")
    version = _scanner_descriptor(document, "grype")
    source_image_id = _scanner_source_image_id(
        document, "grype", expected_image_id, candidate_config_digest,
    )
    descriptor = document["descriptor"]
    database = descriptor.get("db")
    if not isinstance(database, dict) or not database:
        raise BuildImageError("Grype report has no vulnerability database identity")
    counts = {severity: 0 for severity in SEVERITIES}
    today = _utc_today()
    accepted: set[tuple[str, str, str, str]] = set()
    rejected: list[str] = []
    for field in ("matches", "ignoredMatches"):
        matches = document.get(field, [] if field == "ignoredMatches" else None)
        if not isinstance(matches, list):
            raise BuildImageError(f"Grype report {field} is malformed")
        for number, match in enumerate(matches, 1):
            vulnerability = match.get("vulnerability") if isinstance(match, dict) else None
            severity = vulnerability.get("severity") if isinstance(vulnerability, dict) else None
            if severity not in counts:
                raise BuildImageError(
                    f"Grype report {field} entry {number} has an invalid severity"
                )
            counts[severity] += 1
            if severity != "Critical":
                continue
            finding = _finding_identity(match)
            exception = ACCEPTED_CRITICAL_FINDINGS.get(finding)
            if exception is not None and today <= exception[0]:
                accepted.add(finding)
                continue
            cve, _kind, name, package_version = finding
            expired = f", exception expired {exception[0]}" if exception is not None else ""
            rejected.append(f"{cve} in {name} {package_version}{expired}")
    if rejected:
        named = "; ".join(rejected[:MAX_NAMED_FINDINGS])
        more = len(rejected) - MAX_NAMED_FINDINGS
        raise BuildImageError(
            f"vulnerability policy rejected {len(rejected)} critical finding(s): {named}"
            + (f"; and {more} more" if more > 0 else "")
        )
    return {
        "format": "grype-json",
        "scanner_version": version,
        "source_image_id": source_image_id,
        "database_sha256": canonical_sha256(database),
        "severity_counts": counts,
        "policy": {"maximum_allowed_severity": "High", "passed": True},
        "accepted_critical_findings": [
            {
                "id": cve,
                "package_type": kind,
                "package": name,
                "version": package_version,
                "expires": ACCEPTED_CRITICAL_FINDINGS[cve, kind, name, package_version][0].isoformat(),
                "reason": ACCEPTED_CRITICAL_FINDINGS[cve, kind, name, package_version][1],
            }
            for cve, kind, name, package_version in sorted(accepted)
        ],
    }


EVIDENCE_SPECS = {
    "sbom": (EVIDENCE_FILES["sbom"], "syft", validate_sbom),
    "vulnerability_scan": (
        EVIDENCE_FILES["vulnerability_scan"],
        "grype",
        validate_vulnerability_scan,
    ),
}


def _run_scanner(*, scanner: str, image: str, archive: Path) -> bytes:
    # Mount only the public image archive. Binding its parent preserves host
    # directory permissions (often 0700), which scanners without DAC override
    # cannot traverse even when the archive itself is readable.
    mount = f"type=bind,src={archive},dst=/candidate/{archive.name},readonly"
    command = [
        "docker", "run", "--rm", "--pull", "never", "--read-only",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges=true",
        "--mount", mount,
        "--env", "HOME=/tmp",
    ]
    database_volume: str | None = None
    if scanner == "syft":
        command.extend((
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=2147483648",
            "--network", "none", "--env", "SYFT_CHECK_FOR_APP_UPDATE=false",
        ))
    else:
        database_volume = "menhir-grype-db-" + secrets.token_hex(12)
        subprocess.run(
            ["docker", "volume", "create", "--name", database_volume],
            check=True, capture_output=True,
        )
        command.extend((
            "--mount", f"type=volume,src={database_volume},dst=/tmp",
            "--env", "GRYPE_DB_CACHE_DIR=/tmp/grype/db",
            "--env", "GRYPE_CHECK_FOR_APP_UPDATE=false",
        ))
    command.extend((
        image, f"docker-archive:/candidate/{archive.name}",
        "--output", "syft-json" if scanner == "syft" else "json",
    ))
    try:
        completed = subprocess.run(command, check=False, capture_output=True)
        if completed.returncode != 0:
            error = completed.stderr.decode("utf-8", errors="replace").strip()
            raise BuildImageError(f"{scanner} scanner failed: {error[-2000:]}")
        return completed.stdout
    finally:
        if database_volume is not None:
            subprocess.run(
                ["docker", "volume", "rm", "--force", database_volume],
                check=False, capture_output=True,
            )


def _write_evidence(path: Path, raw: bytes) -> str:
    if path.parent.is_symlink():
        raise BuildImageError("evidence destination must not traverse a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        raise BuildImageError(f"evidence destination already exists: {path}")
    with path.open("xb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    return sha256_bytes(raw)


def generate_evidence(*, artifact_root: Path, archive: Path, archive_sha256: str,
                      image_id: str, syft_image: str,
                      grype_image: str) -> dict[str, Any]:
    result: dict[str, Any] = {"required": True}
    scanner_images = {"syft": syft_image, "grype": grype_image}
    candidate_config = archive_config_for_manifest(archive, image_id)
    for kind, (artifact_path, scanner, validator) in EVIDENCE_SPECS.items():
        scanner_image = scanner_images[scanner]
        raw = _run_scanner(scanner=scanner, image=scanner_image, archive=archive)
        summary = validator(raw, image_id, candidate_config)
        result[kind] = {
            "artifact_path": artifact_path,
            "sha256": _write_evidence(artifact_root / artifact_path, raw),
            "scanner_image": scanner_image,
            "subject": {
                "image_id": image_id,
                "image_archive_sha256": archive_sha256,
            },
            "validation": summary,
        }
    return result


def atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="ascii") as handle:
            json.dump(value, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _read_bytes(path: Path, label: str) -> bytes:
    if not path.is_file() or path.is_symlink():
        raise BuildImageError(f"{label} is missing or unsafe")
    return path.read_bytes()


def _read_json_bytes(raw: bytes, label: str) -> dict[str, Any]:
    try:
        value = json.loads(raw.decode("ascii"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise BuildImageError(f"{label} is not valid ASCII JSON") from exc
    if not isinstance(value, dict):
        raise BuildImageError(f"{label} must contain a JSON object")
    return value


def _require_sha256(value: Any, label: str, *, prefixed: bool = False) -> str:
    pattern = DIGEST_RE if prefixed else SHA256_RE
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise BuildImageError(f"{label} is missing or malformed")
    return value


def _verify_artifact_file(root: Path, relative: str, label: str) -> Path:
    allowed = {
        "release-image.tar",
        "release-image-metadata.json",
        "release-image-identity.json",
        *EVIDENCE_FILES.values(),
    }
    if relative not in allowed:
        raise BuildImageError(f"{label} has an unexpected artifact path")
    current = root
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink():
            raise BuildImageError(f"{label} must not traverse a symlink")
    try:
        candidate = current.resolve(strict=True)
        candidate.relative_to(root)
    except (FileNotFoundError, ValueError):
        raise BuildImageError(f"{label} escaped the validation artifact") from None
    if not candidate.is_file() or candidate.is_symlink():
        raise BuildImageError(f"{label} is missing or unsafe")
    return candidate


def create_validation_bundle(args: argparse.Namespace) -> dict[str, Any]:
    repo = args.repo.resolve()
    dockerfile = (repo / args.dockerfile).resolve()
    wheelhouse = (repo / args.wheelhouse).resolve()
    syft_image = _validate_scanner_image(args.syft_image, "syft")
    grype_image = _validate_scanner_image(args.grype_image, "grype")
    commit = git_commit(repo, allow_untracked=True)
    if args.expected_commit and commit != args.expected_commit:
        raise BuildImageError("checked-out commit does not match the resolved validation commit")
    if not dockerfile.is_file() or not wheelhouse.is_dir():
        raise BuildImageError("Dockerfile or wheelhouse is missing")
    if not args.output or not args.identity or not args.image_archive:
        raise BuildImageError("build mode requires metadata, identity, and archive outputs")

    wheel_manifest = sha256_file(wheelhouse / "SHA256SUMS")
    oauth_wheel = oauth_wheel_sha256(wheelhouse)
    image_tag = f"{args.image}:{args.version}"
    expected = {
        "commit": commit,
        "version": args.version,
        "wheel_manifest_sha256": wheel_manifest,
        "oauth_wheel_sha256": oauth_wheel,
    }
    source_date_epoch = git_source_date_epoch(repo, commit)
    with committed_build_context(repo, commit, dockerfile, wheelhouse) as (
        build_repo, build_dockerfile,
    ):
        subprocess.run(build_command(
            repo=build_repo, dockerfile=build_dockerfile, image_tag=image_tag,
            python_base=args.python_base, commit=commit, version=args.version,
            wheel_manifest=wheel_manifest, oauth_wheel=oauth_wheel,
            source_date_epoch=source_date_epoch,
        ), check=True)
    image_id, labels, config_sha256 = inspect_image(image_tag, expected)

    archive_output = args.image_archive.absolute()
    if archive_output.exists() or archive_output.is_symlink():
        raise BuildImageError("image archive output already exists")
    archive = archive_output.resolve()
    subprocess.run(
        ["docker", "image", "save", "--output", str(archive), image_tag], check=True,
    )
    if not archive.is_file() or archive.is_symlink():
        raise BuildImageError("docker did not create a safe image archive")
    # The digest-pinned scanner containers run as non-root users. Docker saves
    # archives mode 0600 on the CI host, so their read-only bind mount must be
    # made readable before scanning the public-source image.
    archive.chmod(0o644)
    archive_sha256 = sha256_file(archive)
    artifact_root = args.output.resolve().parent
    evidence = generate_evidence(
        artifact_root=artifact_root, archive=archive,
        archive_sha256=archive_sha256, image_id=image_id,
        syft_image=syft_image, grype_image=grype_image,
    )
    metadata = {
        "schema": 3,
        "source_repository": args.source_repository,
        "source_commit": commit,
        "image_tag": image_tag,
        "image_id": image_id,
        "config_sha256": config_sha256,
        "image_archive_sha256": archive_sha256,
        "python_base": args.python_base,
        "labels": labels,
        "evidence": evidence,
    }
    metadata_path = args.output.resolve()
    atomic_json(metadata_path, metadata)
    identity = {
        "schema": 2,
        "source_repository": args.source_repository,
        "source_commit": commit,
        "image_tag": image_tag,
        "image_id": image_id,
        "config_sha256": config_sha256,
        "image_archive": {
            "artifact_path": "release-image.tar",
            "sha256": archive_sha256,
        },
        "metadata": {
            "artifact_path": "release-image-metadata.json",
            "sha256": sha256_file(metadata_path),
        },
        "evidence": {
            kind: entry["sha256"] if entry else None
            for kind, entry in evidence.items() if kind != "required"
        },
    }
    atomic_json(args.identity.resolve(), identity)
    return metadata


OCI_MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"
DOCKER_MANIFEST_MEDIA_TYPE = "application/vnd.docker.distribution.manifest.v2+json"
MANIFEST_MEDIA_TYPES = frozenset({OCI_MANIFEST_MEDIA_TYPE, DOCKER_MANIFEST_MEDIA_TYPE})
MAX_MANIFEST_BYTES = 4 * 1024 * 1024


def _archive_manifests(archive: Path) -> list[tuple[str, str]]:
    """``(manifest digest, config digest)`` for each image manifest in ``archive``'s index.

    Each manifest blob must hash to its digest. Docker 29's containerd store saves Docker v2
    manifests here, not OCI ones (#615). An archive without an index, or one that cannot be
    read, yields nothing."""
    found: list[tuple[str, str]] = []
    try:
        with tarfile.open(archive, mode="r:") as tar:
            index_member = tar.extractfile("index.json")
            if index_member is None:
                return []
            index = json.loads(index_member.read(MAX_MANIFEST_BYTES))
            entries = index.get("manifests") if isinstance(index, dict) else None
            for entry in entries if isinstance(entries, list) else []:
                if not isinstance(entry, dict) or entry.get("mediaType") not in MANIFEST_MEDIA_TYPES:
                    continue
                digest = entry.get("digest")
                if not isinstance(digest, str) or DIGEST_RE.fullmatch(digest) is None:
                    continue
                blob = tar.extractfile(f"blobs/sha256/{digest.removeprefix('sha256:')}")
                raw = blob.read(MAX_MANIFEST_BYTES + 1) if blob is not None else b""
                if len(raw) > MAX_MANIFEST_BYTES or "sha256:" + sha256_bytes(raw) != digest:
                    raise BuildImageError("image archive manifest does not match its digest")
                manifest = json.loads(raw)
                config = manifest.get("config") if isinstance(manifest, dict) else None
                config_digest = config.get("digest") if isinstance(config, dict) else None
                if isinstance(config_digest, str) and DIGEST_RE.fullmatch(config_digest):
                    found.append((digest, config_digest))
    except (KeyError, tarfile.TarError, ValueError):
        return []
    return found


def archive_manifest_digests(archive: Path, config_digest: str) -> frozenset[str]:
    """Digests of the image manifests in ``archive``'s index whose config is ``config_digest``."""
    return frozenset(m for m, c in _archive_manifests(archive) if c == config_digest)


def archive_config_for_manifest(archive: Path, manifest_digest: str) -> str | None:
    """The config digest of ``archive``'s manifest ``manifest_digest``, or None if the archive
    holds no such manifest (or more than one config claims it)."""
    configs = {c for m, c in _archive_manifests(archive) if m == manifest_digest}
    return configs.pop() if len(configs) == 1 else None


def archive_image_config(archive: Path, config_digest: str) -> dict[str, Any]:
    """The ``config`` section of ``archive``'s config blob ``config_digest``, hash-checked."""
    try:
        with tarfile.open(archive, mode="r:") as tar:
            blob = tar.extractfile(f"blobs/sha256/{config_digest.removeprefix('sha256:')}")
            raw = blob.read(MAX_MANIFEST_BYTES + 1) if blob is not None else b""
    except (KeyError, tarfile.TarError) as exc:
        raise BuildImageError("image archive has no readable config blob") from exc
    if len(raw) > MAX_MANIFEST_BYTES or "sha256:" + sha256_bytes(raw) != config_digest:
        raise BuildImageError("image archive config does not match its digest")
    try:
        config = json.loads(raw).get("config")
    except (ValueError, AttributeError) as exc:
        raise BuildImageError("image archive config is malformed") from exc
    if not isinstance(config, dict):
        raise BuildImageError("image archive config is malformed")
    return config


def require_image_matches_sealed_candidate(
    *, image_id: str, config_sha256: str, expected_image_id: str, expected_config: str,
    archive: Path | None, id_error: str, config_error: str,
) -> None:
    """Accept a loaded or pulled image as the sealed candidate, or raise.

    The classic image store reports the config digest as the image ID and renders the config
    with its legacy empty fields, which is what validation recorded. The containerd store
    (Docker 29 default) reports the manifest digest and renders the config as stored. That
    path is accepted only for a manifest of ``archive`` (whose bytes the identity pinned), and
    the image's config must then equal the archive's config blob. Without an ``archive`` only
    the classic form is accepted.
    """
    if image_id == expected_image_id:
        config_matches = config_sha256 == expected_config
    elif archive is not None and image_id in archive_manifest_digests(archive, expected_image_id):
        config_matches = config_sha256 == canonical_sha256(
            archive_image_config(archive, expected_image_id),
        )
    else:
        raise BuildImageError(id_error)
    if not config_matches:
        raise BuildImageError(config_error)


def verify_validation_bundle(args: argparse.Namespace, *, load_image: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    if not args.metadata or not args.identity or not args.image_archive:
        raise BuildImageError("verification requires metadata, identity, and image archive inputs")
    metadata_input = args.metadata.absolute()
    if metadata_input.parent.is_symlink():
        raise BuildImageError("validation artifact directory must not be a symlink")
    artifact_root = metadata_input.parent.resolve(strict=True)
    metadata_path = _verify_artifact_file(
        artifact_root, "release-image-metadata.json", "validation metadata",
    )
    identity_path = _verify_artifact_file(
        artifact_root, "release-image-identity.json", "identity manifest",
    )
    archive = _verify_artifact_file(artifact_root, "release-image.tar", "image archive")
    if metadata_input.resolve() != metadata_path:
        raise BuildImageError("metadata input is not the fixed validation artifact")
    if args.identity.resolve() != identity_path or args.image_archive.resolve() != archive:
        raise BuildImageError("identity or archive input is not the fixed validation artifact")
    expected_identity = _require_sha256(args.expected_identity_sha256, "expected identity SHA-256")
    identity_raw = _read_bytes(identity_path, "identity manifest")
    metadata_raw = _read_bytes(metadata_path, "validation metadata")
    if sha256_bytes(identity_raw) != expected_identity:
        raise BuildImageError("downloaded identity manifest digest does not match validation output")
    identity = _read_json_bytes(identity_raw, "identity manifest")
    metadata = _read_json_bytes(metadata_raw, "validation metadata")
    if identity.get("schema") != 2 or metadata.get("schema") != 3:
        raise BuildImageError("unsupported release image metadata schema")

    identity_metadata = identity.get("metadata")
    identity_archive = identity.get("image_archive")
    if not isinstance(identity_metadata, dict) or not isinstance(identity_archive, dict):
        raise BuildImageError("identity manifest artifact bindings are malformed")
    if identity_metadata.get("artifact_path") != "release-image-metadata.json":
        raise BuildImageError("identity manifest names an unexpected metadata artifact")
    if sha256_bytes(metadata_raw) != _require_sha256(identity_metadata.get("sha256"), "metadata SHA-256"):
        raise BuildImageError("downloaded validation metadata digest does not match identity")
    if identity_archive.get("artifact_path") != "release-image.tar":
        raise BuildImageError("identity manifest names an unexpected image archive")
    expected_archive = _require_sha256(identity_archive.get("sha256"), "image archive SHA-256")
    if sha256_file(archive) != expected_archive:
        raise BuildImageError("downloaded image archive digest does not match identity")
    if metadata.get("image_archive_sha256") != expected_archive:
        raise BuildImageError("validation metadata and identity disagree on image archive")

    image_tag = f"{args.image}:{args.version}"
    commit = git_commit(args.repo.resolve(), allow_untracked=True)
    for field, actual, expected in (
        ("source repository", metadata.get("source_repository"), args.source_repository),
        ("identity source repository", identity.get("source_repository"), args.source_repository),
        ("source commit", metadata.get("source_commit"), commit),
        ("identity source commit", identity.get("source_commit"), commit),
        ("image tag", metadata.get("image_tag"), image_tag),
        ("identity image tag", identity.get("image_tag"), image_tag),
        ("Python base", metadata.get("python_base"), args.python_base),
    ):
        if actual != expected:
            raise BuildImageError(f"{field} does not match publication inputs")

    expected_image_id = _require_sha256(metadata.get("image_id"), "image ID", prefixed=True)
    expected_config = _require_sha256(metadata.get("config_sha256"), "config SHA-256")
    if identity.get("image_id") != expected_image_id:
        raise BuildImageError("validation metadata and identity disagree on image ID")
    if identity.get("config_sha256") != expected_config:
        raise BuildImageError("validation metadata and identity disagree on image config")

    evidence = metadata.get("evidence")
    identity_evidence = identity.get("evidence")
    if not isinstance(evidence, dict) or not isinstance(identity_evidence, dict):
        raise BuildImageError("evidence bindings are malformed")
    if set(evidence) != {"required", *EVIDENCE_FILES}:
        raise BuildImageError("validation metadata contains unexpected evidence fields")
    if set(identity_evidence) != set(EVIDENCE_FILES):
        raise BuildImageError("identity manifest contains unexpected evidence fields")
    if evidence.get("required") is not True:
        raise BuildImageError("validation did not mark release evidence as mandatory")
    candidate_config = archive_config_for_manifest(archive, expected_image_id)
    expected_subject = {
        "image_id": expected_image_id,
        "image_archive_sha256": expected_archive,
    }
    for kind, (artifact_path, scanner, validator) in EVIDENCE_SPECS.items():
        entry = evidence.get(kind)
        identity_digest = identity_evidence.get(kind)
        if not isinstance(entry, dict) or entry.get("artifact_path") != artifact_path:
            raise BuildImageError(f"{kind} evidence metadata is malformed")
        digest = _require_sha256(entry.get("sha256"), f"{kind} evidence SHA-256")
        if identity_digest != digest:
            raise BuildImageError(f"{kind} evidence digest does not match identity")
        evidence_file = _verify_artifact_file(artifact_root, artifact_path, kind)
        evidence_raw = _read_bytes(evidence_file, f"{kind} evidence")
        if sha256_bytes(evidence_raw) != digest:
            raise BuildImageError(f"downloaded {kind} evidence digest does not match identity")
        _validate_scanner_image(entry.get("scanner_image"), scanner)
        if entry.get("subject") != expected_subject:
            raise BuildImageError(f"{kind} evidence names the wrong candidate subject")
        validation = validator(evidence_raw, expected_image_id, candidate_config)
        if entry.get("validation") != validation:
            raise BuildImageError(f"{kind} parsed validation does not match its report")

    labels = metadata.get("labels")
    if not isinstance(labels, dict):
        raise BuildImageError("validation metadata labels are malformed")
    expected_labels = {
        "commit": commit,
        "version": args.version,
        "wheel_manifest_sha256": _require_sha256(
            labels.get("wheel_manifest_sha256"), "wheel manifest SHA-256",
        ),
        "oauth_wheel_sha256": _require_sha256(
            labels.get("oauth_wheel_sha256"), "OAuth wheel SHA-256",
        ),
    }
    if labels != expected_labels:
        raise BuildImageError("validation metadata labels do not match publication inputs")
    if load_image:
        subprocess.run(["docker", "image", "load", "--input", str(archive)], check=True)
    image_id, actual_labels, config_sha256 = inspect_image(image_tag, expected_labels)
    # The classic image store reports the config digest as the image ID and renders the
    # config with its legacy empty fields, which is what validation recorded. The containerd
    # store (Docker 29 default) reports the manifest digest and renders the config as stored.
    # That path is accepted only for a manifest of this archive, whose bytes the identity
    # pinned above, and its loaded config must equal the archive's config blob.
    require_image_matches_sealed_candidate(
        image_id=image_id, config_sha256=config_sha256,
        expected_image_id=expected_image_id, expected_config=expected_config,
        archive=archive,
        id_error="loaded image ID does not match validation identity",
        config_error="loaded image config does not match validation identity",
    )
    if actual_labels != labels:
        raise BuildImageError("loaded image labels do not match validation metadata")
    return metadata, identity


def _push_digest(image_tag: str) -> str:
    result = subprocess.run(
        ["docker", "push", image_tag], check=True, capture_output=True, text=True,
    )
    matches = PUSH_DIGEST_RE.findall(result.stdout + "\n" + result.stderr)
    if not matches:
        raise BuildImageError("docker push did not report a registry manifest digest")
    return matches[-1]


def remote_manifest_digest(image_tag: str) -> str | None:
    result = subprocess.run(
        ["docker", "buildx", "imagetools", "inspect", image_tag],
        check=False, capture_output=True, text=True,
    )
    if result.returncode != 0:
        message = (result.stdout + "\n" + result.stderr).lower()
        if any(marker in message for marker in ("manifest unknown", "no such manifest", "not found")):
            return None
        raise BuildImageError(f"could not inspect remote tag: {message.strip()}")
    matches = REMOTE_DIGEST_RE.findall(result.stdout)
    if len(matches) != 1:
        raise BuildImageError("remote manifest digest is missing or malformed")
    digest = matches[0]
    return _require_sha256(digest, "remote manifest digest", prefixed=True)


def _verify_remote_candidate(
    *, repository: str, digest: str, metadata: dict[str, Any], archive: Path | None = None,
) -> None:
    digest_ref = f"{repository}@{digest}"
    subprocess.run(["docker", "pull", digest_ref], check=True)
    remote_id, remote_labels, remote_config = inspect_image(
        digest_ref, metadata["labels"],
    )
    require_image_matches_sealed_candidate(
        image_id=remote_id, config_sha256=remote_config,
        expected_image_id=metadata["image_id"], expected_config=metadata["config_sha256"],
        archive=archive,
        id_error="registry candidate image ID differs from the sealed candidate",
        config_error="registry candidate config differs from the sealed candidate",
    )
    if remote_labels != metadata["labels"]:
        raise BuildImageError("registry candidate labels differ from the sealed candidate")
    if remote_manifest_digest(digest_ref) != digest:
        raise BuildImageError("digest-pinned registry candidate did not verify")


def publish_candidate(
    metadata: dict[str, Any], *, archive: Path | None = None,
) -> tuple[str, bool, str]:
    image_tag = metadata["image_tag"]
    # Passed through only when known, so the verifier is called exactly as before otherwise.
    archive_kwargs: dict[str, Path] = {} if archive is None else {"archive": archive}
    repository, separator, _version = image_tag.rpartition(":")
    if not separator:
        raise BuildImageError("release image tag is malformed")
    candidate_tag = f"{repository}:candidate-{metadata['image_archive_sha256']}"
    subprocess.run(["docker", "image", "tag", image_tag, candidate_tag], check=True)
    existing = remote_manifest_digest(candidate_tag)
    if existing is not None:
        _verify_remote_candidate(
            repository=repository, digest=existing, metadata=metadata, **archive_kwargs,
        )
        return existing, True, candidate_tag
    published_digest = _push_digest(candidate_tag)
    if remote_manifest_digest(candidate_tag) != published_digest:
        raise BuildImageError("candidate tag changed during registry verification")
    _verify_remote_candidate(
        repository=repository, digest=published_digest, metadata=metadata, **archive_kwargs,
    )
    return published_digest, False, candidate_tag


def publish_bundle(args: argparse.Namespace) -> dict[str, Any]:
    metadata, identity = verify_validation_bundle(args, load_image=True)
    # verify_validation_bundle pinned args.image_archive to the identity-bound archive.
    image_archive = getattr(args, "image_archive", None)
    digest, idempotent, candidate_tag = (
        publish_candidate(metadata)
        if image_archive is None
        else publish_candidate(metadata, archive=image_archive.resolve())
    )
    repository = metadata["image_tag"].rpartition(":")[0]
    publication = {
        "schema": 2,
        "source_repository": metadata["source_repository"],
        "validation_identity_sha256": args.expected_identity_sha256,
        "source_commit": metadata["source_commit"],
        "image_tag": metadata["image_tag"],
        "image_id": metadata["image_id"],
        "config_sha256": metadata["config_sha256"],
        "image_archive_sha256": metadata["image_archive_sha256"],
        "registry_digest": digest,
        "image_ref": f"{repository}@{digest}",
        "candidate_tag": candidate_tag,
        "candidate_ref": f"{candidate_tag}@{digest}",
        "idempotent_existing_candidate": idempotent,
        "evidence": identity["evidence"],
    }
    if not args.output:
        raise BuildImageError("publish mode requires a publication metadata output")
    atomic_json(args.output.resolve(), publication)
    return publication


def _validate_common_args(args: argparse.Namespace) -> None:
    if VERSION_RE.fullmatch(args.version) is None:
        raise BuildImageError("version must match <major>.<minor>.<patch>-<sequence>")
    remainder = args.image.removeprefix("ghcr.io/")
    if (remainder == args.image or "/" not in remainder or "@" in args.image
            or ":" in remainder):
        raise BuildImageError("image must be an untagged ghcr.io repository")
    if re.search(r"@sha256:[0-9a-f]{64}$", args.python_base) is None:
        raise BuildImageError("python base must be digest-pinned")
    if args.expected_commit and re.fullmatch(r"[0-9a-f]{40}", args.expected_commit) is None:
        raise BuildImageError("expected commit must be a full commit digest")
    if args.source_repository != CANONICAL_SOURCE_REPOSITORY:
        raise BuildImageError("source repository must be the canonical Archolith/menhir repository")


def run(args: argparse.Namespace) -> dict[str, Any]:
    _validate_common_args(args)
    if args.mode == "build":
        return create_validation_bundle(args)
    if args.mode == "verify":
        metadata, _identity = verify_validation_bundle(args, load_image=True)
        return metadata
    if args.mode == "publish":
        return publish_bundle(args)
    raise BuildImageError(f"unsupported mode: {args.mode}")


def parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser(description=__doc__)
    value.add_argument("--mode", choices=("build", "verify", "publish"), default="build")
    value.add_argument("--version", required=True)
    value.add_argument("--image", required=True, help="repository name without tag")
    value.add_argument("--python-base", required=True)
    value.add_argument("--repo", type=Path, default=Path.cwd())
    value.add_argument("--dockerfile", type=Path, default=Path("deploy/Dockerfile"))
    value.add_argument("--wheelhouse", type=Path, default=Path("deploy/wheelhouse"))
    value.add_argument("--expected-commit")
    value.add_argument("--source-repository", required=True)
    value.add_argument("--output", type=Path)
    value.add_argument("--metadata", type=Path)
    value.add_argument("--identity", type=Path)
    value.add_argument("--image-archive", type=Path)
    value.add_argument("--expected-identity-sha256")
    value.add_argument("--syft-image")
    value.add_argument("--grype-image")
    return value


def _failure_message(exc: Exception) -> str:
    """One line, because the workflow reports the last line matching the failure prefix."""
    message = str(exc)
    if isinstance(exc, subprocess.CalledProcessError):
        for output in (exc.stderr, exc.stdout):
            if isinstance(output, bytes):
                output = output.decode("utf-8", errors="replace")
            detail = " ".join((output or "").split())
            if detail:
                # Redact before trimming, so a cut can't leave part of a credential.
                detail = CREDENTIAL_RE.sub("[redacted]", detail)
                message = f"{message}: {detail[-MAX_FAILURE_DETAIL_CHARS:]}"
                break
    return message


def main(argv: Sequence[str] | None = None) -> int:
    try:
        metadata = run(parser().parse_args(argv))
    except (BuildImageError, OSError, subprocess.CalledProcessError, ValueError) as exc:
        print(f"release image operation failed: {_failure_message(exc)}")
        return 1
    print(json.dumps(metadata, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
