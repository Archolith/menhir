"""#814: the snapshot secret filter refuses common credential files and secrets inside files.

Before this, the filter matched a short list of exact basenames and extensions, so `menhir sync`
uploaded `.git-credentials`, `kubeconfig`, Terraform state, renamed SSH keys, anything under
`.ssh/`, and any tracked text file holding a private key.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from menhir.snapshot.bundler import build_plan
from menhir.snapshot.policy import (
    Decision,
    SelectionPolicy,
    secret_content_label,
    secret_risk_label,
)

pytestmark = pytest.mark.unit

# Built at runtime so this file holds no real-looking key for any scanner to trip on.
_PEM_HEADER = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
_PEM_FOOTER = "-----END " + "OPENSSH PRIVATE KEY-----"
_PEM_BODY = "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW"
PEM_KEY = f"{_PEM_HEADER}\n{_PEM_BODY}\n{_PEM_BODY}\n{_PEM_FOOTER}\n".encode()
AWS_KEY_ID = ("AKIA" + "Q3EGRZ2XHNM7UWTP").encode()


@pytest.mark.parametrize(
    "path",
    [
        "credentials",
        ".aws/credentials",
        ".git-credentials",
        "kubeconfig",
        "deploy/prod.kubeconfig",
        ".docker/config.json",
        "home/.docker/config.json",
        ".kube/config",
        "home/.kube/config",
        ".config/gcloud/application_default_credentials.json",
        ".config/gcloud/credentials.db",
        "home/.config/gcloud/legacy_credentials/a/adc.json",
        ".config/gh/hosts.yml",
        ".azure/accessTokens.json",
        "service-account.json",
        "gcp/service-account-prod.json",
        "service_account.json",
        "infra/prod.tfvars",
        "infra/prod.tfvars.json",
        "infra/terraform.tfstate",
        "infra/terraform.tfstate.backup",
        "infra/terraform.tfstate.1700000000.backup",
        "vpn/office.ovpn",
        "id_rsa_work",
        "keys/id_ed25519.old",
        "id_rsa.bak",
        "id_ecdsa_deploy",
        "id_rsa-backup",
        "id_rsa~",
        "id_rsa2",
        "id_rsa (copy)",
        ".ssh/id_ed25519.pub",
        ".secrets/token.txt",
        ".ssh/config",
        "home/.ssh/known_hosts",
        ".gnupg/pubring.kbx",
        "ops/.aws/config",
    ],
)
def test_credential_names_and_directories_are_refused(path: str) -> None:
    assert secret_risk_label(path) is not None
    assert SelectionPolicy(max_file_bytes=1_000_000).classify(path, 10).decision is Decision.REFUSE


@pytest.mark.parametrize(
    "path",
    [
        ".env.example",
        "id_rsa.pub",
        "keys/id_ed25519_work.pub",
        "pkg/ssh/id_rsa.go",
        "tests/id_ed25519_test.py",
        "id_rsax",
        "src/id_rsa_parser.tsx",
        "pkg/id_rsa.scala",
        "id_rsa.pub.bak",
        "id_rsa2.pub",
        "src/config/gcloud.py",
        "src/kube/config",
        "config.json",
        "src/docker/config.json",
        "infra/prod.tfvars.example",
        "docs/credentials.md",
        "src/secrets_manager.py",
        "src/main.py",
    ],
)
def test_public_keys_templates_and_ordinary_files_still_travel(path: str) -> None:
    assert secret_risk_label(path) is None


def test_a_secret_directory_skips_the_whole_subtree_for_the_scanner() -> None:
    """The scanner asks about a directory as `<dir>/.`; a secret directory is not entered."""
    policy = SelectionPolicy(max_file_bytes=1_000_000)
    assert policy.classify(".ssh/.", 0).decision is Decision.REFUSE
    assert policy.classify("src/.", 0).decision is Decision.INCLUDE


def _indented(block: bytes, indent: bytes = b"  ") -> bytes:
    return b"".join(indent + line for line in block.splitlines(keepends=True))


def test_a_private_key_block_in_any_file_is_detected() -> None:
    assert secret_content_label(PEM_KEY) is not None
    assert secret_content_label(PEM_KEY.replace(b"\n", b"\r\n")) is not None


def test_an_indented_key_in_a_yaml_block_scalar_is_detected() -> None:
    assert secret_content_label(b"name: app\ntls_key: |\n" + _indented(PEM_KEY)) is not None
    assert secret_content_label(b"key: |\n" + _indented(PEM_KEY, b"\t")) is not None


def test_a_key_inside_a_json_string_is_detected() -> None:
    """A cloud service-account key file writes the key with escaped line breaks."""
    escaped = PEM_KEY.replace(b"\n", b"\\n")
    body = b'{"type": "service_account", "private_key": "' + escaped + b'"}\n'
    assert secret_content_label(body) is not None


@pytest.mark.parametrize(
    "template",
    [b"aws_access_key_id = %s\n", b"creds=%s_prod\n", b"KEY_%s\n", b'"%s"'],
)
def test_an_aws_access_key_id_is_detected(template: bytes) -> None:
    assert secret_content_label(template % AWS_KEY_ID) is not None


@pytest.mark.parametrize("prefix", [b"ABIA", b"ACCA", b"ASIA"])
def test_other_aws_credential_prefixes_are_detected(prefix: bytes) -> None:
    assert secret_content_label(b"id = " + prefix + AWS_KEY_ID[4:] + b"\n") is not None


def _split_literals(block: bytes) -> bytes:
    """The key as a Go or Python fixture writes it: one quoted string per line, joined by `+`."""
    lines = block.decode().splitlines()
    return ("KEY = " + " +\n    ".join(f'"{line}\\n"' for line in lines) + "\n").encode()


@pytest.mark.parametrize(
    "build",
    [
        _split_literals,
        lambda block: b"PRIVATE_KEY=" + block.replace(b"\n", b" ") + b"\n",
        lambda block: b'{"k": "' + block.replace(
            b"\n", b"\\nProc-Type: 4,ENCRYPTED\\nDEK-Info: AES-128-CBC,0011AABB\\n\\n", 1
        ).replace(b"\n", b"\\n") + b'"}',
        lambda block: b'KEY = "' + block.replace(b"\n", b"") + b'"\n',
        lambda block: b'{"outer": "{\\"k\\": \\"' + block.replace(b"\n", b"\\\\n") + b'\\"}"}',
        lambda block: b'KEY = "' + block.replace(b"\n", b"\\n\\\n", 1) + b'"\n',
        lambda block: block.replace(b"\n", b"\n" + b" " * 60, 1),
    ],
    ids=[
        "split-string-literals", "one-line-with-spaces", "encrypted-json", "no-line-breaks",
        "json-inside-json", "backslash-continuation", "deep-indent",
    ],
)
def test_other_ways_of_writing_a_key_are_detected(build) -> None:
    assert secret_content_label(build(PEM_KEY)) is not None


def test_a_long_run_of_spaces_after_a_header_does_not_hang() -> None:
    assert secret_content_label(_PEM_HEADER.encode() + b" " * 200_000 + b"!") is None


def test_an_aws_id_inside_a_longer_token_is_not_flagged() -> None:
    assert secret_content_label(b"X" + AWS_KEY_ID + b"\n") is None
    assert secret_content_label(AWS_KEY_ID + b"Z\n") is None


@pytest.mark.parametrize(
    "body",
    [
        # Source that only spells the header, as a parser or a test does.
        b'HEADER = "-----BEGIN RSA PRIVATE KEY-----\\n{body}"\n',
        b'PEM = f"-----BEGIN PRIVATE KEY-----\\n{BODY}\\nabcDEFghiJKLmnoPQRstuVWXyz0123456789+/AAAA"\n',
        b"if line.startswith('-----BEGIN PRIVATE KEY-----'):\n    pass\n",
        b'KEY = "-----BEGIN PRIVATE KEY-----" + BODY_THAT_IS_A_PLACEHOLDER_NAME_OF_FORTY_CHARS\n',
        # AWS documents ids ending in EXAMPLE for examples.
        b"key = 'AKIAIOSFODNN7EXAMPLE'\n",
        b"-----BEGIN PUBLIC KEY-----\n" + b"A" * 64 + b"\n-----END PUBLIC KEY-----\n",
        b"print('hello')\n",
    ],
)
def test_ordinary_content_is_not_flagged(body: bytes) -> None:
    assert secret_content_label(body) is None


# --- through the bundler, on a real repository ---------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True, timeout=30)


def _write(root: Path, rel: str, body: bytes) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(body)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    try:
        _git(root, "init", "--quiet")
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:  # pragma: no cover
        pytest.skip(f"git unavailable: {exc}")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "core.autocrlf", "false")
    _write(root, "src/main.py", b"print('hello')\n")
    _write(root, "config/settings.yaml", b"signing_key: |\n" + _indented(PEM_KEY))
    _write(root, "deploy/aws.ini", b"aws_access_key_id = " + AWS_KEY_ID + b"\n")
    _write(root, ".git-credentials", b"https://user:token@example.invalid\n")
    _write(root, ".secrets/api.txt", b"token\n")
    _write(root, "id_rsa_work", b"not really\n")
    _write(root, "id_rsa.pub", b"ssh-ed25519 AAAA test\n")
    _write(root, ".env.example", b"API_KEY=\n")
    _git(root, "add", "-A")
    _git(root, "commit", "--quiet", "-m", "initial")
    return root


def test_the_bundle_refuses_secret_files_and_keeps_the_rest(repo: Path) -> None:
    plan = build_plan(repo)

    refused = {r.path for r in plan.refusals}
    bundled = {f.path for f in plan.manifest.files}
    assert refused == {
        "config/settings.yaml",
        "deploy/aws.ini",
        ".git-credentials",
        ".secrets/api.txt",
        "id_rsa_work",
    }
    assert bundled == {"src/main.py", "id_rsa.pub", ".env.example"}


def test_allow_path_still_overrides_a_content_refusal(repo: Path) -> None:
    policy = SelectionPolicy(
        max_file_bytes=1_000_000, allowed_secret_paths=frozenset({"config/settings.yaml"})
    )

    plan = build_plan(repo, policy=policy)

    assert "config/settings.yaml" in {f.path for f in plan.manifest.files}
    assert "config/settings.yaml" not in {r.path for r in plan.refusals}


def test_the_policy_version_records_the_new_rules() -> None:
    """Observations and manifests from an older client name policy 1, so the server can say
    which side to upgrade instead of failing on a path the old rules let through."""
    from menhir.snapshot.protocol import BUNDLE_POLICY_VERSION

    assert BUNDLE_POLICY_VERSION == 2


def test_an_observation_listing_a_secret_directory_is_refused() -> None:
    from menhir.snapshot.observation import ObservationError, _validate_paths

    base = {"directories": [], "files": []}
    with pytest.raises(ObservationError):
        _validate_paths({**base, "directories": [[".ssh", "other"]]})
    _validate_paths({**base, "directories": [[".env", "other"]]})


def test_the_observation_scan_leaves_out_a_file_holding_a_key(tmp_path: Path) -> None:
    """An observation carries signatures and docstrings, so its scan applies the content rule,
    or a key in source would reach the server through `--send-observation`."""
    from menhir.infrastructure.project_scanner_selection import SelectionRules

    _write(tmp_path, "src/aws.py", b'def connect(key_id="' + AWS_KEY_ID + b'"):\n    pass\n')
    _write(tmp_path, "src/main.py", b"print('hello')\n")
    rules = SelectionRules(tmp_path, None, check_secret_content=True)

    assert not rules.file_selected(str(tmp_path / "src/aws.py"), "src/aws.py")
    assert rules.file_selected(str(tmp_path / "src/main.py"), "src/main.py")


def test_local_ingest_keeps_indexing_a_file_holding_a_fixture_key(tmp_path: Path) -> None:
    """Nothing leaves the machine on local ingest, so a test file with a fixture key stays in
    the structure graph."""
    from menhir.infrastructure.project_scanner_selection import SelectionRules

    _write(tmp_path, "tests/test_rsa.py", b'KEY = """' + PEM_KEY + b'"""\n')
    rules = SelectionRules(tmp_path, None)

    assert rules.file_selected(str(tmp_path / "tests/test_rsa.py"), "tests/test_rsa.py")


def test_an_unreadable_file_fails_the_observation_scan(tmp_path: Path, monkeypatch) -> None:
    """Absence must not authorize pruning: a file the content check cannot read stops the scan
    instead of quietly dropping out of it."""
    import builtins

    from menhir.infrastructure.project_scanner_core import ScanReadError
    from menhir.infrastructure.project_scanner_selection import SelectionRules

    _write(tmp_path, "src/main.py", b"print('hello')\n")
    rules = SelectionRules(tmp_path, None, check_secret_content=True)
    real_open = builtins.open

    def refuse(path, *args, **kwargs):
        if str(path).endswith("main.py"):
            raise PermissionError("locked")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", refuse)
    with pytest.raises(ScanReadError):
        rules.file_selected(str(tmp_path / "src/main.py"), "src/main.py")


def test_scan_observation_turns_the_content_check_on(tmp_path: Path, monkeypatch) -> None:
    from menhir.snapshot import observation_scan

    seen: list[bool] = []

    class _Scanner:
        def __init__(self, *, check_secret_content: bool = False) -> None:
            seen.append(check_secret_content)

        def scan(self, root):
            raise ValueError("stop here")

    monkeypatch.setattr(observation_scan, "ProjectScanner", _Scanner)
    monkeypatch.setattr(observation_scan, "_checked_root", lambda path: path)
    with pytest.raises(observation_scan.ObservationScanError):
        observation_scan.scan_observation(tmp_path)
    assert seen == [True]
