import base64
import hashlib
import json

import pytest

from menhir.domain.document_query_cursor import (
    QueryCursor,
    decode_query_cursor,
    encode_query_cursor,
)

NS = "tenant-a"
DIGEST = hashlib.sha256(b"query").hexdigest()
REVISION = 7
SECRET = b"k" * 32


def cursor(**overrides):
    fields = {
        "namespace": NS,
        "query_digest": DIGEST,
        "snapshot_revision": REVISION,
        "offset": 3,
    }
    fields.update(overrides)
    return QueryCursor(**fields)


def expected_binding():
    return {
        "namespace": NS,
        "query_digest": DIGEST,
        "snapshot_revision": REVISION,
    }


def sign(payload: bytes, secret: bytes = SECRET) -> str:
    sig = __import__("hmac").new(
        secret, b"menhir-document-query-cursor-v1\x00" + payload, "sha256"
    ).digest()
    return (
        base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")
        + "."
        + base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
    )


def signed_payload(node: dict, secret: bytes = SECRET) -> str:
    payload = json.dumps(node, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sign(payload, secret)


def raw_node(**overrides):
    fields = {
        "version": 1,
        "namespace": NS,
        "query_digest": DIGEST,
        "snapshot_revision": REVISION,
        "offset": 3,
    }
    fields.update(overrides)
    return fields


# --- constructor validation -------------------------------------------------


def test_roundtrip():
    token = encode_query_cursor(cursor(), secret=SECRET)
    decoded = decode_query_cursor(token, secret=SECRET, **expected_binding())
    assert decoded == cursor()
    assert decoded.offset == 3


def test_roundtrip_default_namespace():
    # Unicode namespaces are only valid if they pass the group_id rule; the
    # rule is ASCII-only, so 'default' is the canonical valid alternative.
    query = cursor(namespace="default")
    token = encode_query_cursor(query, secret=SECRET)
    decoded = decode_query_cursor(
        token,
        secret=SECRET,
        namespace="default",
        query_digest=DIGEST,
        snapshot_revision=REVISION,
    )
    assert decoded == query


def test_frozen_and_field_access():
    query = cursor()
    with pytest.raises(Exception):
        query.offset = 4


def test_invalid_namespaces_are_refused():
    with pytest.raises(ValueError):
        cursor(namespace="")
    with pytest.raises(ValueError):
        cursor(namespace="  tenant  ")
    with pytest.raises(ValueError):
        cursor(namespace="bad space")
    with pytest.raises(ValueError):
        cursor(namespace=7)


@pytest.mark.parametrize("digest", [
    "",
    "ZZZ",
    DIGEST.upper(),
    DIGEST[:-1],
    DIGEST + "0",
    5,
])
def test_invalid_digests_are_refused(digest):
    with pytest.raises(ValueError):
        cursor(query_digest=digest)


@pytest.mark.parametrize("value", [
    0,
    -1,
    2**63,
    2**63 - 1 + 1,
    True,
    False,
    1.0,
    "7",
    None,
])
def test_invalid_snapshot_revisions_are_refused(value):
    with pytest.raises(ValueError):
        cursor(snapshot_revision=value)


@pytest.mark.parametrize("value", [
    -1,
    2**63,
    True,
    2.5,
    "3",
    None,
])
def test_invalid_offsets_are_refused(value):
    with pytest.raises(ValueError):
        cursor(offset=value)


def test_extreme_valid_integers_roundtrip():
    query = cursor(snapshot_revision=2**63 - 1, offset=2**63 - 1)
    decoded = decode_query_cursor(
        encode_query_cursor(query, secret=SECRET),
        secret=SECRET,
        namespace=NS,
        query_digest=DIGEST,
        snapshot_revision=2**63 - 1,
    )
    assert decoded == query


# --- secret handling --------------------------------------------------------


@pytest.mark.parametrize("secret", [
    b"",
    b"k" * 31,
    b"k" * 4097,
    "k" * 32,
    None,
    12345,
])
def test_invalid_secrets_are_refused_as_configuration_errors(secret):
    with pytest.raises(ValueError):
        encode_query_cursor(cursor(), secret=secret)
    with pytest.raises(ValueError):
        decode_query_cursor(
            "a.b", secret=secret, **expected_binding()
        )


def test_maximum_secret_length_is_accepted():
    token = encode_query_cursor(cursor(), secret=b"k" * 4096)
    assert decode_query_cursor(token, secret=b"k" * 4096, **expected_binding())


def test_wrong_key_is_refused_and_no_secret_leaks():
    token = encode_query_cursor(cursor(), secret=SECRET)
    with pytest.raises(ValueError, match="invalid query cursor") as info:
        decode_query_cursor(token, secret=b"j" * 32, **expected_binding())
    assert "k" * 32 not in str(info.value)


def test_repr_and_errors_do_not_contain_secret():
    token = encode_query_cursor(cursor(), secret=SECRET)
    with pytest.raises(ValueError) as info:
        decode_query_cursor(token + "x", secret=SECRET, **expected_binding())
    assert SECRET.decode("ascii") not in str(info.value)
    assert SECRET.decode("ascii") not in repr(cursor())


# --- token format and tampering ---------------------------------------------


def test_token_has_two_base64url_parts_without_padding():
    token = encode_query_cursor(cursor(), secret=SECRET)
    payload_text, signature_text = token.split(".")
    assert "=" not in token
    assert "+" not in token and "/" not in token
    base64.urlsafe_b64decode(payload_text + "==")
    base64.urlsafe_b64decode(signature_text + "==")


@pytest.mark.parametrize("token", [
    "",
    "not-a-token",
    "a.b.c",
    ".",
    "AAAA",
    "AAAA.",
    ".AAAA",
])
def test_malformed_tokens_are_refused(token):
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(token, secret=SECRET, **expected_binding())


@pytest.mark.parametrize("token", [None, 5, b"AAAA.AAAA", ["a", "b"], 3.14])
def test_arbitrary_token_types_are_refused(token):
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(token, secret=SECRET, **expected_binding())


def test_oversize_token_is_refused_before_decode():
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor("A" * 4097 + ".AAAA", secret=SECRET, **expected_binding())


def test_non_ascii_token_is_refused():
    token = encode_query_cursor(cursor(), secret=SECRET)
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(token[:-1] + "\u00e9", secret=SECRET, **expected_binding())


def test_padded_base64_is_refused():
    token = encode_query_cursor(cursor(), secret=SECRET)
    payload_text, signature_text = token.split(".")
    padded = (
        base64.urlsafe_b64encode(
            base64.urlsafe_b64decode(payload_text + "==")
        ).decode("ascii")
        + "."
        + signature_text
    )
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(padded, secret=SECRET, **expected_binding())


def test_noncanonical_base64_is_refused():
    # Flip one valid payload char to a different char that decodes from the
    # same first byte family; canonical re-encoding check rejects it.
    token = encode_query_cursor(cursor(), secret=SECRET)
    payload_text, _ = token.split(".")
    alternative = ("A" if payload_text[0] != "A" else "B") + payload_text[1:]
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(
            alternative + "." + token.split(".")[1], secret=SECRET, **expected_binding()
        )


def test_signature_byte_tamper_is_refused():
    token = encode_query_cursor(cursor(), secret=SECRET)
    payload_text, signature_text = token.split(".")
    flipped = signature_text[:-2] + (
        "AA" if signature_text[-2:] != "AA" else "BB"
    )
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(
            payload_text + "." + flipped, secret=SECRET, **expected_binding()
        )


def test_field_byte_tamper_is_refused():
    token = encode_query_cursor(cursor(), secret=SECRET)
    payload_text, signature_text = token.split(".")
    payload = bytearray(base64.urlsafe_b64decode(payload_text + "=="))
    payload[0] ^= 0x01
    tampered = base64.urlsafe_b64encode(bytes(payload)).rstrip(b"=").decode("ascii")
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(
            tampered + "." + signature_text, secret=SECRET, **expected_binding()
        )


# --- signed payload content rules -------------------------------------------


def test_signed_malformed_json_is_refused():
    payload = b"{not json"
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(sign(payload), secret=SECRET, **expected_binding())


def test_signed_json_array_is_refused():
    payload = b"[1,2]"
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(sign(payload), secret=SECRET, **expected_binding())


def test_signed_duplicate_keys_are_refused():
    raw = (
        '{"offset":3,"offset":3,"namespace":"' + NS + '","query_digest":"'
        + DIGEST + '","snapshot_revision":7,"version":1}'
    )
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(
            sign(raw.encode("utf-8")), secret=SECRET, **expected_binding()
        )


@pytest.mark.parametrize("overrides", [
    {"offset": "3"},
    {"offset": 3.0},
    {"offset": True},
    {"offset": -1},
    {"offset": 2**63},
    {"snapshot_revision": 0},
    {"snapshot_revision": True},
    {"snapshot_revision": 7.5},
    {"namespace": "other-tenant"},
    {"namespace": ""},
    {"namespace": None},
    {"query_digest": "0" * 64},
    {"query_digest": DIGEST.upper()},
    {"version": 2},
    {"version": "1"},
    {"version": 1.0},
    {"version": True},
])
def test_signed_wrong_field_values_are_refused(overrides):
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(
            signed_payload(raw_node(**overrides)), secret=SECRET, **expected_binding()
        )


def test_signed_missing_and_unknown_fields_are_refused():
    node = raw_node()
    del node["offset"]
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(signed_payload(node), secret=SECRET, **expected_binding())
    node = raw_node(extra=1)
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(signed_payload(node), secret=SECRET, **expected_binding())


def test_signed_noncanonical_json_is_refused():
    # Same values, but whitespace-padded key order / spacing differs from the
    # canonical compact sorted encoding.
    node = raw_node()
    text = json.dumps(node, sort_keys=True, indent=1).encode("utf-8")
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(sign(text), secret=SECRET, **expected_binding())
    reordered = json.dumps(
        raw_node(), sort_keys=False, separators=(",", ":")
    ).encode("utf-8")
    if reordered != json.dumps(
        raw_node(), sort_keys=True, separators=(",", ":")
    ).encode("utf-8"):
        with pytest.raises(ValueError, match="invalid query cursor"):
            decode_query_cursor(sign(reordered), secret=SECRET, **expected_binding())


def test_signed_invalid_utf8_is_refused():
    token = sign(b'{"offset":\xff}')
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(token, secret=SECRET, **expected_binding())


def test_signed_nan_and_floats_are_refused():
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(
            sign(b'{"offset":NaN}'), secret=SECRET, **expected_binding()
        )
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(
            sign(b'{"offset":3.0}'), secret=SECRET, **expected_binding()
        )


def test_oversize_signed_payload_is_refused():
    node = raw_node()
    node["namespace"] = "a" * 2049
    payload = json.dumps(node, sort_keys=True, separators=(",", ":")).encode("utf-8")
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(sign(payload), secret=SECRET, **expected_binding())


# --- expected binding -------------------------------------------------------


def test_binding_mismatches_are_refused():
    token = encode_query_cursor(cursor(), secret=SECRET)
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(
            token,
            secret=SECRET,
            namespace="other-tenant",
            query_digest=DIGEST,
            snapshot_revision=REVISION,
        )
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(
            token,
            secret=SECRET,
            namespace=NS,
            query_digest="0" * 64,
            snapshot_revision=REVISION,
        )
    with pytest.raises(ValueError, match="invalid query cursor"):
        decode_query_cursor(
            token,
            secret=SECRET,
            namespace=NS,
            query_digest=DIGEST,
            snapshot_revision=REVISION + 1,
        )


def test_binding_validation_reuses_constructor_rules():
    token = encode_query_cursor(cursor(), secret=SECRET)
    with pytest.raises(ValueError):
        decode_query_cursor(
            token, secret=SECRET, namespace="bad space",
            query_digest=DIGEST, snapshot_revision=REVISION,
        )
    with pytest.raises(ValueError):
        decode_query_cursor(
            token, secret=SECRET, namespace=NS,
            query_digest="short", snapshot_revision=True,
        )


def test_token_is_not_encrypted_but_is_authenticated():
    token = encode_query_cursor(cursor(), secret=SECRET)
    payload_text = token.split(".")[0]
    payload = base64.urlsafe_b64decode(payload_text + "==")
    assert NS.encode("utf-8") in payload
    assert DIGEST.encode("ascii") in payload


def test_no_expiry_claim_in_payload():
    token = encode_query_cursor(cursor(), secret=SECRET)
    payload = base64.urlsafe_b64decode(token.split(".")[0] + "==")
    node = json.loads(payload)
    assert set(node) == {
        "version", "namespace", "query_digest", "snapshot_revision", "offset"
    }


@pytest.mark.parametrize("binding", [
    {"namespace": ""}, {"query_digest": "bad"}, {"snapshot_revision": True},
])
def test_invalid_expected_bindings_have_uniform_errors(binding):
    expected = expected_binding() | binding
    with pytest.raises(ValueError, match="^invalid query cursor$"):
        decode_query_cursor(encode_query_cursor(cursor(), secret=SECRET), secret=SECRET, **expected)


def test_signed_deep_json_refuses_without_recursion_error():
    raw = b"[" * 1000 + b"0" + b"]" * 1000
    with pytest.raises(ValueError, match="^invalid query cursor$"):
        decode_query_cursor(sign(raw), secret=SECRET, **expected_binding())


def test_signature_checked_before_json_parser(monkeypatch):
    import menhir.domain.document_query_cursor as codec
    def never(*args, **kwargs):
        pytest.fail("unauthenticated bytes reached JSON parser")
    token = sign(b"malformed", secret=b"wrong key" * 4)
    monkeypatch.setattr(codec.json, "loads", never)
    with pytest.raises(ValueError, match="^invalid query cursor$"):
        decode_query_cursor(token, secret=SECRET, **expected_binding())


def test_nonzero_base64_padding_bits_refuse_same_signature_bytes():
    token = encode_query_cursor(cursor(), secret=SECRET)
    payload, signature = token.split(".")
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    index = alphabet.index(signature[-1])
    assert index % 4 == 0
    altered = signature[:-1] + alphabet[index + 1]
    assert base64.urlsafe_b64decode(altered + "=") == base64.urlsafe_b64decode(signature + "=")
    with pytest.raises(ValueError, match="^invalid query cursor$"):
        decode_query_cursor(payload + "." + altered, secret=SECRET, **expected_binding())
