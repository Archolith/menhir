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


def test_a_base64_encoded_key_in_a_kubernetes_secret_is_detected() -> None:
    import base64

    encoded = base64.b64encode(PEM_KEY)
    assert secret_content_label(b"data:\n  tls.key: " + encoded + b"\n") is not None
    certificate = PEM_KEY.replace(b"OPENSSH PRIVATE KEY", b"CERTIFICATE")
    assert secret_content_label(b"tls.crt: " + base64.b64encode(certificate) + b"\n") is None


@pytest.mark.parametrize(
    "build",
    [
        lambda block: block.replace(b"\n", b"\nCharset: UTF-8\n", 1),
        lambda block: b'<key>' + block.replace(b"\n", b"&#10;") + b"</key>",
        lambda block: b'{"k": "' + block.replace(b"\n", b"\\u000a") + b'"}',
    ],
    ids=["any-armor-header", "xml-character-reference", "json-unicode-escape"],
)
def test_more_line_break_spellings_are_detected(build) -> None:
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
    _write(root, "README.md", b"# proj\n")
    _write(root, "pyproject.toml", b"[project]\nname = 'proj'\n")
    _write(root, "config/settings.yaml", b"signing_key: |\n" + _indented(PEM_KEY))
    _write(root, "deploy/aws.ini", b"aws_access_key_id = " + AWS_KEY_ID + b"\n")
    _write(root, ".git-credentials", b"https://user:token@example.invalid\n")
    _write(root, ".secrets/api.txt", b"token\n")
    _write(root, "id_rsa_work", b"not really\n")
    _write(root, "id_rsa.pub", b"ssh-ed25519 AAAA test\n")
    _write(root, ".env", b"API_KEY=live\n")
    _write(root, ".env.example", b"API_KEY=\n")
    _git(root, "add", "-A", "-f")
    _git(root, "commit", "--quiet", "-m", "initial")
    return root


def _commit(repo: Path, rel: str, body: bytes) -> None:
    _write(repo, rel, body)
    _git(repo, "add", "-f", rel)
    _git(repo, "commit", "--quiet", "-m", rel)


def test_by_default_only_what_the_scanner_reads_is_sent(repo: Path) -> None:
    """The user's choice for #814: config, data and secret files stay on the machine, declared
    as omissions so the server does not read them as deleted, and nothing blocks the sync."""
    plan = build_plan(repo)

    assert not plan.blocked
    assert {f.path for f in plan.manifest.files} == {"src/main.py", "README.md", "pyproject.toml"}
    kept = {o.path for o in plan.manifest.omissions if o.reason == "not_selected"}
    assert kept == {
        "config/settings.yaml",
        "deploy/aws.ini",
        ".git-credentials",
        "id_rsa_work",
        "id_rsa.pub",
        ".env",
        ".env.example",
        ".secrets/api.txt",
    }


def test_a_key_in_a_source_file_still_refuses_the_sync(repo: Path) -> None:
    _commit(repo, "src/aws.py", b'KEY_ID = "' + AWS_KEY_ID + b'"\n')

    plan = build_plan(repo)

    assert {r.path for r in plan.refusals} == {"src/aws.py"}


def test_a_listed_file_is_sent_and_still_checked(repo: Path) -> None:
    _commit(repo, ".menhir-sync", b"# send config too\nconfig/\n*.ini\n.env.example\n")
    _commit(repo, "config/app.yaml", b"port: 8080\n")

    plan = build_plan(repo)

    bundled = {f.path for f in plan.manifest.files}
    assert {"config/app.yaml", ".env.example", ".menhir-sync"} <= bundled
    assert {r.path for r in plan.refusals} == {"config/settings.yaml", "deploy/aws.ini"}


def test_allow_path_sends_one_secret_and_says_so_in_the_manifest(repo: Path) -> None:
    _commit(repo, "src/aws.py", b'KEY_ID = "' + AWS_KEY_ID + b'"\n')
    policy = SelectionPolicy(max_file_bytes=1_000_000, allowed_secret_paths=frozenset({"src/aws.py"}))

    plan = build_plan(repo, policy=policy)

    assert "src/aws.py" in {f.path for f in plan.manifest.files}
    assert plan.refusals == ()
    assert plan.manifest.allowed_secret_paths == ("src/aws.py",)


def test_an_invalid_sync_list_stops_the_sync_with_a_clear_error(repo: Path) -> None:
    from menhir.snapshot.bundler import BundlerError

    _write(repo, ".menhir-sync", b"!src/\n")

    with pytest.raises(BundlerError, match="only adds files"):
        build_plan(repo)


# --- approvals tied to file contents (owner decision, December 23, 2026) -----------------------


def _approve(repo: Path, rel: str, *patterns: str) -> None:
    """Add the approval line the user would paste from `--approve`, plus any patterns."""
    from menhir.snapshot.protocol import sha256_hex
    from menhir.snapshot.sync_scope import approval_line

    digest = sha256_hex((repo / rel).read_bytes())
    body = "".join(f"{p}\n" for p in patterns) + approval_line(rel, digest) + "\n"
    _commit(repo, ".menhir-sync", body.encode())


def test_an_approved_fixture_is_sent_for_exactly_its_contents(repo: Path) -> None:
    _commit(repo, "tests/fixtures/key.py", b'KEY = """' + PEM_KEY + b'"""\n')
    _approve(repo, "tests/fixtures/key.py")

    plan = build_plan(repo)

    assert not plan.blocked
    assert "tests/fixtures/key.py" in {f.path for f in plan.manifest.files}
    assert plan.manifest.allowed_secret_paths == ("tests/fixtures/key.py",)


def test_editing_an_approved_file_refuses_it_again(repo: Path) -> None:
    _commit(repo, "tests/fixtures/key.py", b'KEY = """' + PEM_KEY + b'"""\n')
    _approve(repo, "tests/fixtures/key.py")
    _write(repo, "tests/fixtures/key.py", b'KEY = """' + PEM_KEY + b'"""\nOTHER = 1\n')

    plan = build_plan(repo)

    (refusal,) = plan.refusals
    assert refusal.path == "tests/fixtures/key.py"
    assert "changed since it was approved" in refusal.label


def test_an_approval_covers_a_name_match_in_scope(repo: Path) -> None:
    _approve(repo, "id_rsa_work", "id_rsa_work")

    plan = build_plan(repo)

    assert "id_rsa_work" in {f.path for f in plan.manifest.files}
    assert "id_rsa_work" in plan.manifest.allowed_secret_paths
    assert not plan.blocked


def test_an_approval_never_puts_a_file_in_scope(repo: Path) -> None:
    """Round 9: a stale approval must not carry an edited file out of the machine."""
    _commit(repo, "config/prod.yaml", b'token: "' + AWS_KEY_ID + b'"\n')
    _approve(repo, "config/prod.yaml")
    _write(repo, "config/prod.yaml", b"password: hunter2-not-matched\n")

    plan = build_plan(repo)

    assert "config/prod.yaml" not in {f.path for f in plan.manifest.files}
    kept = {o.path for o in plan.manifest.omissions if o.reason == "not_selected"}
    assert "config/prod.yaml" in kept


def test_an_approval_does_not_cover_another_file(repo: Path) -> None:
    _commit(repo, "src/a.py", b'A = "' + AWS_KEY_ID + b'"\n')
    _commit(repo, "src/b.py", b'B = "' + AWS_KEY_ID + b'"\n')
    _approve(repo, "src/a.py")

    plan = build_plan(repo)

    assert {r.path for r in plan.refusals} == {"src/b.py"}


def test_an_approved_file_over_the_size_limit_is_omitted_before_it_is_read(repo: Path) -> None:
    _approve(repo, "id_rsa_work", "id_rsa_work")
    policy = SelectionPolicy(max_file_bytes=4)

    plan = build_plan(repo, policy=policy)

    assert "id_rsa_work" in {o.path for o in plan.manifest.omissions if o.reason == "oversize"}


def test_approve_refuses_a_file_over_the_size_limit(repo: Path) -> None:
    from menhir.snapshot.bundler import BundlerError, approve_secret_paths

    with pytest.raises(BundlerError, match="per-file limit"):
        approve_secret_paths([str(repo / "id_rsa_work")], max_file_bytes=4)
    assert not (repo / ".menhir-sync").exists()


@pytest.mark.parametrize("line", ["./deploy/./x.json", "deploy/../x.json"])
def test_patterns_with_dot_segments_are_rejected(line: str) -> None:
    from menhir.snapshot.sync_scope import SyncListError, parse_sync_list

    with pytest.raises(SyncListError):
        parse_sync_list(line + "\n")


def test_a_leading_dot_slash_anchors_the_pattern_at_the_root() -> None:
    from menhir.snapshot.sync_scope import parse_sync_list

    patterns, _ = parse_sync_list("./config.yaml\n")
    assert patterns == ("/config.yaml",)


@pytest.mark.parametrize(
    "line",
    [
        "approve sha256:abc src/a.py",
        "approve src/a.py",
        "approve sha256:" + "0" * 64,
        "approve sha256:" + "0" * 64 + " ../outside.py",
        "approve sha256:" + "0" * 64 + " /etc/passwd",
    ],
)
def test_a_malformed_approval_is_rejected(line: str) -> None:
    from menhir.snapshot.sync_scope import SyncListError, parse_sync_list

    with pytest.raises(SyncListError):
        parse_sync_list(line + "\n")


def test_a_unicode_line_separator_never_becomes_a_pattern() -> None:
    """Round 9: `k<U+2028>*` once split into an approval for `k` and a pattern `*`."""
    from menhir.snapshot.sync_scope import SyncListError, parse_sync_list

    assert parse_sync_list("docs/\u2028x\n")[0] == ("docs/\u2028x",)
    with pytest.raises(SyncListError, match="cannot hold"):
        parse_sync_list("approve sha256:" + "0" * 64 + " k\u2028*\n")


@pytest.mark.parametrize("path", ["k\u2028x.pem", " lead.pem", "trail.pem ", "tab\tx.pem"])
def test_a_name_an_approval_line_cannot_hold_is_not_approvable(path: str) -> None:
    from menhir.snapshot.sync_scope import approvable

    assert not approvable(path)
    assert approvable("tests/my key.pem")


def test_an_escaped_trailing_space_is_kept() -> None:
    from menhir.snapshot.sync_scope import parse_sync_list

    assert parse_sync_list("data\\ \nconfig   \n")[0] == ("data\\ ", "config")


def test_collapsing_double_stars_leaves_a_partial_segment_alone() -> None:
    from menhir.snapshot.sync_scope import parse_sync_list

    assert parse_sync_list("x/**/**b\n")[0] == ("x/**/**b",)


@pytest.mark.parametrize(
    "token",
    [
        "ghp_" + "a1" * 18,
        "github_pat_" + "B2" * 20,
        "glpat-" + "c3" * 10,
        "xoxb-1234567890-" + "d" * 12,
        "sk_live_" + "e4" * 12,
        "sk-ant-api03-" + "f5" * 20,
        "AIza" + "g" * 35,
    ],
)
def test_an_access_token_in_a_source_file_is_detected(token: str) -> None:
    assert secret_content_label(f'TOKEN = "{token}"\n'.encode()) == "file contains an access token"


@pytest.mark.parametrize(
    "body",
    [
        b"risk-ant-model = 1\n",
        b'prefix = "ghp_"\n',
        b"desk_live_feed = True\n",
        b"name = 'sk-ant-'\n",
    ],
)
def test_token_prefixes_alone_are_not_flagged(body: bytes) -> None:
    assert secret_content_label(body) is None


# --- review round 7 -----------------------------------------------------------------------------

_CERT = ("-----BEGIN " + "CERTIFICATE-----\nMIIBszCCAVmgAwIBAgIU\n-----END " + "CERTIFICATE-----\n")


@pytest.mark.parametrize("prefix", [b"", b"x", b"xy", _CERT.encode()])
def test_a_private_key_encoded_after_other_bytes_is_detected(prefix: bytes) -> None:
    import base64

    value = base64.b64encode(prefix + PEM_KEY)
    assert secret_content_label(b"tls.pem: " + value + b"\n") == "file contains a private key"


def test_a_wrapped_encoded_key_is_detected() -> None:
    import base64

    value = base64.encodebytes(_CERT.encode() + PEM_KEY)  # wrapped at 76 characters
    assert secret_content_label(b"data: |\n" + value) == "file contains a private key"


def test_an_encoded_certificate_alone_is_not_flagged() -> None:
    import base64

    assert secret_content_label(b"ca.crt: " + base64.b64encode(_CERT.encode()) + b"\n") is None


def test_many_double_star_segments_match_quickly(tmp_path: Path) -> None:
    import time

    deep = "a/" + "/".join(["d"] * 30) + "/x.yaml"
    started = time.monotonic()
    assert not _selected_by(tmp_path, "**/" * 40 + "nomatch\na/" + "*/**/" * 8 + "z", deep)
    assert time.monotonic() - started < 10


def test_an_over_limit_file_a_name_rule_matches_is_omitted_not_refused(repo: Path) -> None:
    _commit(repo, ".menhir-sync", b"id_rsa_work\n")

    plan = build_plan(repo, policy=SelectionPolicy(max_file_bytes=4))

    assert "id_rsa_work" in {o.path for o in plan.manifest.omissions if o.reason == "oversize"}
    assert "id_rsa_work" not in {r.path for r in plan.refusals}


def test_approve_does_not_hash_a_different_file_under_the_tracked_name(repo: Path) -> None:
    import sys

    from menhir.snapshot.bundler import BundlerError, approve_secret_paths

    if sys.platform in {"darwin", "win32"}:
        pytest.skip("needs a case-sensitive filesystem")
    _commit(repo, "keys/foo.pem", PEM_KEY)
    _write(repo, "keys/Foo.pem", PEM_KEY + b"other\n")
    with pytest.raises(BundlerError, match="not tracked"):
        approve_secret_paths([str(repo / "keys/Foo.pem")])


def test_repeated_double_stars_are_collapsed_and_capped() -> None:
    from menhir.snapshot.sync_scope import SyncListError, parse_sync_list

    assert parse_sync_list("a/**/**/**/b\n")[0] == ("a/**/b",)
    with pytest.raises(SyncListError, match="segments"):
        parse_sync_list("a/" + "**/x/" * 9 + "z\n")


@pytest.mark.parametrize("path", ["app/models/user.rb", "src/test/groovy/FooSpec.groovy", "db/schema.sql"])
def test_code_the_scanner_keeps_as_file_rows_is_in_the_default_scope(path: str) -> None:
    from menhir.snapshot.sync_scope import SyncScope

    assert SyncScope().includes(path)


def test_approve_refuses_an_untracked_file(repo: Path) -> None:
    from menhir.snapshot.bundler import BundlerError, approve_secret_paths

    _write(repo, "tests/new.pem", PEM_KEY)
    with pytest.raises(BundlerError, match="not tracked"):
        approve_secret_paths([str(repo / "tests/new.pem")])


def test_approve_refuses_a_file_a_sync_leaves_out(repo: Path) -> None:
    from menhir.snapshot.bundler import BundlerError, approve_secret_paths

    _commit(repo, "node_modules/pkg/key.pem", PEM_KEY)
    with pytest.raises(BundlerError, match="never sent"):
        approve_secret_paths([str(repo / "node_modules/pkg/key.pem")])


def test_an_approval_takes_gits_spelling_of_the_path(tmp_path: Path) -> None:
    from menhir.snapshot.bundler import _ApprovalContext, _IndexEntry, _tracked_spelling
    from menhir.snapshot.sync_scope import SyncScope

    tracked = {"tests/Fixtures/key.pem": _IndexEntry(mode="100644", path="tests/Fixtures/key.pem")}
    ctx = _ApprovalContext(
        root_resolved=tmp_path,
        scope=SyncScope(),
        policy=SelectionPolicy(max_file_bytes=100),
        tracked=tracked,
        folded={"tests/fixtures/key.pem": ["tests/Fixtures/key.pem"]},
    )
    assert _tracked_spelling("x", "tests/fixtures/key.pem", ctx) == "tests/Fixtures/key.pem"


# --- review round 10 ----------------------------------------------------------------------------


def test_gitignore_does_not_keep_a_tracked_default_file_local(repo: Path) -> None:
    """Pins what the docs now say: only `git rm --cached` keeps a tracked default file out."""
    _commit(repo, ".gitignore", b"src/settings.py\n")
    _commit(repo, "src/settings.py", b'PASSWORD = "not-matched"\n')

    assert "src/settings.py" in {f.path for f in build_plan(repo).manifest.files}


def test_a_byte_order_mark_does_not_swallow_the_first_line(repo: Path) -> None:
    from menhir.snapshot.protocol import sha256_hex
    from menhir.snapshot.sync_scope import approval_line

    _commit(repo, "src/t.py", b'K = "' + AWS_KEY_ID + b'"\n')
    line = approval_line("src/t.py", sha256_hex((repo / "src/t.py").read_bytes()))
    _commit(repo, ".menhir-sync", ("\ufeff" + line + "\n").encode())

    assert not build_plan(repo).blocked


@pytest.mark.parametrize(
    ("path", "pattern"),
    [
        ("fixture.json", "/fixture.json"),
        pytest.param(
            "a/[x]*.json",
            "/a/\\[x]\\*.json",
            marks=pytest.mark.skipif(
                __import__("sys").platform == "win32", reason="no * in Windows file names"
            ),
        ),
        ("!keys.json", "/!keys.json"),
        ("#notes.txt", "/#notes.txt"),
    ],
)
def test_the_suggested_pattern_selects_exactly_one_file(
    tmp_path: Path, path: str, pattern: str
) -> None:
    from menhir.snapshot.sync_scope import literal_pattern

    assert literal_pattern(path) == pattern
    assert _selected_by(tmp_path, pattern, path)


def test_the_suggested_pattern_escapes_a_trailing_space() -> None:
    # A bundle path cannot end in a space, but the helper must still not lose one.
    from menhir.snapshot.sync_scope import literal_pattern

    assert literal_pattern("trail ") == "/trail\\ "


def test_a_suggested_root_pattern_does_not_reach_into_subdirectories(tmp_path: Path) -> None:
    root = tmp_path / "anchored"
    root.mkdir()
    _git(root, "init", "--quiet")
    for rel in ("fixture.json", "deploy/fixture.json"):
        _write(root, rel, b"{}\n")
    _write(root, ".menhir-sync", b"/fixture.json\n")
    _git(root, "add", "-f", "fixture.json", "deploy/fixture.json", ".menhir-sync")

    files = {f.path for f in build_plan(root).manifest.files}
    assert "fixture.json" in files
    assert "deploy/fixture.json" not in files


def test_a_long_sync_list_is_passed_to_git_through_a_file(repo: Path) -> None:
    patterns = "".join(f"/generated/{'x' * 50}{n}.yaml\n" for n in range(900))
    _commit(repo, ".menhir-sync", (patterns + "config/\n").encode())

    plan = build_plan(repo)

    assert "config/settings.yaml" in {r.path for r in plan.refusals} | {
        f.path for f in plan.manifest.files
    }


def test_a_missing_out_of_scope_file_is_not_counted_as_deleted(repo: Path) -> None:
    (repo / "config/settings.yaml").unlink()

    assert build_plan(repo).manifest.deleted_count == 0


def test_a_missing_in_scope_file_is_counted_as_deleted(repo: Path) -> None:
    (repo / "src/main.py").unlink()

    assert build_plan(repo).manifest.deleted_count == 1


def test_a_second_approval_for_one_path_is_refused() -> None:
    from menhir.snapshot.sync_scope import SyncListError, approval_line, parse_sync_list

    body = approval_line("a.py", "1" * 64) + "\n" + approval_line("a.py", "2" * 64) + "\n"
    with pytest.raises(SyncListError, match="twice"):
        parse_sync_list(body)


def test_everything_the_default_scope_sends_counts_as_source_for_key_names() -> None:
    from menhir.snapshot import policy, sync_scope

    assert sync_scope._SOURCE_SUFFIXES <= policy._KEY_NAMED_SOURCE_EXTENSIONS
    assert secret_risk_label("db/id_rsa_rotation.sql") is None


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("*.yaml", "deep/dir/app.yaml", True),
        ("config/*.json", "config/a.json", True),
        ("config/*.json", "other/config/a.json", False),
        ("deploy/*.json", "deploy/secrets/prod.json", False),
        ("deploy/**", "deploy/secrets/prod.json", True),
        ("**/*.yaml", "app.yaml", True),
        ("**/*.yaml", "a/b/app.yaml", True),
        ("docs/", "docs/a/b.md", True),
        ("docs/", "src/docs/a.md", True),
        ("docs/", "docs", False),
        ("docs", "docs/a.md", True),
        ("/docs", "src/docs/a.md", False),
        ("/docs", "docs/a.md", True),
        ("./config.yaml", "config.yaml", True),
        ("./config.yaml", "services/payments/config.yaml", False),
        ("deploy/**", "deploy", False),
        ("deploy/**", "deploy/run", True),
    ],
)
def test_sync_list_patterns(tmp_path: Path, pattern: str, path: str, expected: bool) -> None:
    """Matched by git itself, so these pin git's `.gitignore` semantics as Menhir uses them."""
    assert _selected_by(tmp_path, pattern, path) is expected


def _selected_by(tmp_path: Path, sync_list: str, path: str) -> bool:
    """Whether a sync of a repository holding only *path* sends it under *sync_list*."""
    root = tmp_path / "patterns"
    root.mkdir()
    _git(root, "init", "--quiet")
    _write(root, path, b"value: 1\n")
    _write(root, ".menhir-sync", (sync_list + "\n").encode())
    _git(root, "add", "-f", path, ".menhir-sync")
    plan = build_plan(root)
    return path in {f.path for f in plan.manifest.files}


@pytest.mark.parametrize(
    "path",
    ["src/a.py", "web/app.tsx", "go.mod", "Cargo.toml", "requirements-dev.txt", "poetry.lock",
     "docs/README.rst", "README", "CLAUDE.md", ".agent/README.md", ".gitignore", "pkg/package.json",
     "gradlew"],
)
def test_the_default_scope_covers_what_the_scanner_reads(path: str) -> None:
    from menhir.snapshot.sync_scope import scanner_reads

    assert scanner_reads(path)


@pytest.mark.parametrize(
    "path",
    ["config.yaml", "docs/guide.md", "data/rows.csv", "deploy.sh", ".env", "notes.txt",
     "fixtures/readme_secrets.json", "README.env"],
)
def test_the_default_scope_leaves_out_config_data_and_docs(path: str) -> None:
    from menhir.snapshot.sync_scope import scanner_reads

    assert not scanner_reads(path)


# --- observations: free text is redacted before it leaves, and refused if it did not ---------------


def _observation_of(tmp_path: Path, source: bytes) -> bytes:
    from menhir.infrastructure.project_scanner import ProjectScanner
    from menhir.snapshot.observation import encode_observation

    _write(tmp_path, "src/creds.py", source)
    return encode_observation(ProjectScanner().scan(tmp_path))


def test_a_key_in_a_signature_default_never_reaches_the_observation(tmp_path: Path) -> None:
    source = b'def connect(key_id="' + AWS_KEY_ID + b'"):\n    """Uses ' + AWS_KEY_ID + b'."""\n'

    payload = _observation_of(tmp_path, source)

    assert AWS_KEY_ID not in payload
    assert b"[redacted secret]" in payload
    assert b"connect" in payload


def test_the_server_refuses_an_observation_that_still_holds_a_secret(tmp_path: Path) -> None:
    import hashlib
    import json

    from menhir.snapshot.observation import (
        ObservationError,
        _canonical,
        decode_observation,
    )

    payload = _observation_of(tmp_path, b"def connect(key_id=None):\n    pass\n")
    data = json.loads(payload)
    data.pop("digest")
    row = next(row for row in data["symbols"] if row[1] == "connect")
    row[5] = row[5].replace("None", '"' + AWS_KEY_ID.decode() + '"')
    data["digest"] = hashlib.sha256(_canonical(data)).hexdigest()

    with pytest.raises(ObservationError, match="observation.secret"):
        decode_observation(_canonical(data))


def test_redaction_cannot_leave_a_match_behind() -> None:
    """Replacing one token can put the marker next to another; one pass over every pattern at
    once, repeated until stable, leaves nothing for the server to refuse."""
    from menhir.snapshot.policy import redact_secret_text, secret_text_found

    text = "AIza" + "B" * 35 + "ghp_" + "c" * 36
    assert not secret_text_found(redact_secret_text(text))


def test_redaction_never_lengthens_text() -> None:
    import re

    from menhir.snapshot.policy import _TEXT_SECRET_PATTERNS, REDACTED_SECRET

    parser = getattr(re, "_parser", None)
    if parser is None:  # pragma: no cover - private module moved
        pytest.skip("re._parser unavailable")
    for pattern in _TEXT_SECRET_PATTERNS:
        shortest = parser.parse(pattern.pattern, pattern.flags).getwidth()[0]
        assert shortest >= len(REDACTED_SECRET), pattern.pattern


@pytest.mark.parametrize(
    "text",
    [
        "ghp_" + "a" * 36,
        "github_pat_" + "b" * 40,
        "glpat-" + "c" * 20,
        "xoxb-1234567890-abcdef",
        "sk_live_" + "d" * 24,
        "sk-ant-" + "e" * 40,
        "AIza" + "f" * 35,
        # An encoded key header, built here so this file holds no encoded key itself.
        __import__("base64").b64encode(_PEM_HEADER.encode()).decode(),
    ],
)
def test_text_redaction_covers_common_tokens(text: str) -> None:
    from menhir.snapshot.policy import redact_secret_text, secret_text_found

    redacted = redact_secret_text(f"value={text} end")
    assert text not in redacted
    assert not secret_text_found(redacted)


# --- the server's archive check ---------------------------------------------------------------


def _bundle(entries: list[tuple[str, bytes]]) -> bytes:
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("snapshot.json", b"{}")
        for name, body in entries:
            archive.writestr("content/" + name, body)
    return buffer.getvalue()


def _materialize(tmp_path: Path, blob: bytes, **kwargs):
    from menhir.snapshot.archive_plan import plan_archive
    from menhir.snapshot.extraction_lease import LeaseStore
    from menhir.snapshot.extraction_writer import materialize

    leases = LeaseStore(tmp_path / "leases", ttl_s=60.0)
    lease = leases.acquire(project_key="proj", upload_id="snap-1", owner="worker-a")
    root = tmp_path / "roots" / "snap-1"
    return root, materialize(blob, plan_archive(blob), root, lease=lease, leases=leases, **kwargs)


@pytest.mark.parametrize(
    ("name", "body"),
    [(".env", b"K=1\n"), ("src/aws.py", b'K = "' + AWS_KEY_ID + b'"\n'), ("k.yaml", PEM_KEY)],
)
def test_the_server_refuses_a_snapshot_holding_a_secret(tmp_path: Path, name: str, body: bytes) -> None:
    """An old or careless client: the server checks names and contents again (#814)."""
    from menhir.snapshot.extraction_writer import ERR_SECRET_RISK, ExtractionError

    with pytest.raises(ExtractionError) as caught:
        _materialize(tmp_path, _bundle([("src/main.py", b"x = 1\n"), (name, body)]))

    assert caught.value.code == ERR_SECRET_RISK
    assert not (tmp_path / "roots" / "snap-1").exists()


def test_the_server_honours_the_manifests_allowed_paths(tmp_path: Path) -> None:
    blob = _bundle([("src/aws.py", b'K = "' + AWS_KEY_ID + b'"\n')])

    root, result = _materialize(tmp_path, blob, allowed_secret_paths=frozenset({"src/aws.py"}))

    assert (root / "content" / "src" / "aws.py").exists()
    assert result.file_count == 2


def test_allowed_paths_round_trip_through_the_manifest() -> None:
    from menhir.snapshot.protocol import FileRecord, SnapshotManifest

    record = FileRecord(path="src/aws.py", size=1, sha256="0" * 64)
    manifest = SnapshotManifest.build(
        display_name="p", files=[record], allowed_secret_paths=["src/aws.py", "not/bundled.py"]
    )
    parsed = SnapshotManifest.from_mapping(manifest.as_json())

    assert manifest.allowed_secret_paths == ("src/aws.py",)
    assert parsed.allowed_secret_paths == ("src/aws.py",)
    # Without overrides the manifest is byte-identical to one written before the field existed.
    plain = SnapshotManifest.build(display_name="p", files=[record])
    assert "allowed_secret_paths" not in plain.as_json()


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


