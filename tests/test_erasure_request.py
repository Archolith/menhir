"""Strict reading of the stored request of an EXPLICIT_ERASURE journal row."""

import json

import pytest

from menhir.services.erasure_request import (
    DAMAGED_REQUEST,
    NAMESPACE_KEY_PREFIX,
    DamagedEraseRequestError,
    StoredRequest,
    inventory_scope,
    read_request,
)

pytestmark = [pytest.mark.unit]

TARGET = "c6eac00e-2bd4-497d-81b3-1fd3bc50a2da"
OTHER = "0f7b1e6e-4bb1-4f8e-9a7e-3d1e2f4a5b6c"
FENCE = "5c0a2b1d-1234-4a5b-8c9d-0e1f2a3b4c5d"
SECRET = "SECRET-STORED-TEXT"
# Deep enough that parsing it must fail with RecursionError.
TOO_DEEP = "[" * 20000 + "]" * 20000


def raw_row(request_json, *, target_key=None, target_uuid=TARGET):
    return {
        "op_id": "op-1",
        "kind": "EXPLICIT_ERASURE",
        "requested_at": "2026-01-01T00:00:00+00:00",
        "target_key": target_key,
        "target_uuid": target_uuid,
        "request_json": request_json,
    }


def memory_row(payload, *, target_uuid=TARGET):
    return raw_row(json.dumps(payload), target_uuid=target_uuid)


def namespace_row(payload, *, group="g"):
    return raw_row(
        json.dumps(payload),
        target_key=f"{NAMESPACE_KEY_PREFIX}{group}",
        target_uuid=None,
    )


# --------------------------------------------------------------------- damaged request_json

DAMAGED_RAW = [
    pytest.param(None, id="null"),
    pytest.param(7, id="number"),
    pytest.param(b'{"targets": []}', id="bytes"),
    pytest.param({"targets": [TARGET]}, id="object"),
    pytest.param("", id="empty"),
    pytest.param("   ", id="blank"),
    pytest.param("not json", id="not-json"),
    pytest.param(TOO_DEEP, id="too-deep"),
    pytest.param("[1, 2]", id="array"),
    pytest.param('"text"', id="string"),
    pytest.param("null", id="json-null"),
    pytest.param("true", id="json-true"),
]


@pytest.mark.parametrize("raw", DAMAGED_RAW)
@pytest.mark.parametrize(
    "target_key, target_uuid, namespaces",
    [
        pytest.param(None, TARGET, set(), id="memory"),
        pytest.param(f"{NAMESPACE_KEY_PREFIX}g", None, {"g"}, id="namespace"),
    ],
)
def test_unreadable_request_json_is_damaged(raw, target_key, target_uuid, namespaces):
    row = raw_row(raw, target_key=target_key, target_uuid=target_uuid)
    with pytest.raises(DamagedEraseRequestError):
        read_request(row, set(namespaces))


def test_missing_request_json_is_damaged():
    row = raw_row(None)
    del row["request_json"]
    with pytest.raises(DamagedEraseRequestError):
        read_request(row, set())


# --------------------------------------------------------------------- wrong present types

WRONG_TYPES_MEMORY = [
    pytest.param({"targets": [TARGET], "namespace": 5}, id="namespace-number"),
    pytest.param({"targets": [TARGET], "namespace": ["g"]}, id="namespace-list"),
    pytest.param({"targets": [TARGET], "namespace": None, "scoped_namespace": 5}, id="scope-number"),
    pytest.param({"targets": [TARGET], "namespace": None, "caller_namespace": 5}, id="caller-number"),
    pytest.param({"targets": TARGET, "namespace": None}, id="targets-string"),
    pytest.param({"targets": None, "namespace": None}, id="targets-null"),
    pytest.param({"targets": [TARGET, 1], "namespace": None}, id="targets-number-item"),
    pytest.param({"targets": [TARGET, ""], "namespace": None}, id="targets-empty-item"),
    pytest.param({"targets": [TARGET, None], "namespace": None}, id="targets-null-item"),
    pytest.param({"targets": [TARGET], "fence_uuids": FENCE, "namespace": None}, id="fence-string"),
    pytest.param({"targets": [TARGET], "fence_uuids": None, "namespace": None}, id="fence-null"),
    pytest.param({"targets": [TARGET], "fence_uuids": [""], "namespace": None}, id="fence-empty"),
    pytest.param({"targets": [TARGET], "fence_uuids": [1], "namespace": None}, id="fence-number"),
    pytest.param({"targets": [TARGET], "namespace_keys": "k", "namespace": None}, id="keys-string"),
    pytest.param({"targets": [TARGET], "namespace_keys": 5, "namespace": None}, id="keys-number"),
    pytest.param({"targets": [TARGET], "namespace_keys": [""], "namespace": None}, id="keys-empty"),
    pytest.param({"targets": [TARGET], "namespace_keys": [None], "namespace": None}, id="keys-null"),
    pytest.param({"targets": [TARGET], "twin_missing": "yes", "namespace": None}, id="twin-string"),
    pytest.param({"targets": [TARGET], "twin_missing": None, "namespace": None}, id="twin-null"),
    pytest.param({"targets": [TARGET], "twin_missing": 1, "namespace": None}, id="twin-int"),
]

WRONG_TYPES_NAMESPACE = [
    pytest.param({"targets": [], "namespace": 5, "scoped_namespace": None}, id="namespace-number"),
    pytest.param({"targets": [], "namespace": "g", "scoped_namespace": 5}, id="scope-number"),
    pytest.param({"targets": [], "namespace": "g", "caller_namespace": 5}, id="caller-number"),
    pytest.param({"targets": "x", "namespace": "g"}, id="targets-string"),
    pytest.param({"targets": [], "namespace": "g", "fence_uuids": None}, id="fence-null"),
    pytest.param({"targets": [], "namespace": "g", "fence_uuids": [""]}, id="fence-empty"),
    pytest.param({"targets": [], "namespace": "g", "namespace_keys": "k"}, id="keys-string"),
    pytest.param({"targets": [], "namespace": "g", "twin_missing": "yes"}, id="twin-string"),
]


@pytest.mark.parametrize("payload", WRONG_TYPES_MEMORY)
def test_wrong_type_in_memory_row_is_damaged(payload):
    with pytest.raises(DamagedEraseRequestError):
        read_request(memory_row(payload), set())


@pytest.mark.parametrize("payload", WRONG_TYPES_NAMESPACE)
def test_wrong_type_in_namespace_row_is_damaged(payload):
    with pytest.raises(DamagedEraseRequestError):
        read_request(namespace_row(payload), {"g"})


# --------------------------------------------------------------------- kind disagreement

@pytest.mark.parametrize(
    "target_key, namespaces",
    [
        pytest.param(None, {"g"}, id="keyless-with-subjects"),
        pytest.param("other:g", {"g"}, id="wrong-prefix-with-subjects"),
        pytest.param(7, {"g"}, id="number-key-with-subjects"),
        pytest.param(NAMESPACE_KEY_PREFIX, {"g"}, id="empty-rest-with-subjects"),
        pytest.param(f"{NAMESPACE_KEY_PREFIX}g", set(), id="key-without-subjects"),
    ],
)
def test_kind_disagreement_is_damaged(target_key, namespaces):
    row = raw_row(
        json.dumps({"targets": [TARGET], "namespace": None}),
        target_key=target_key,
        target_uuid=TARGET,
    )
    with pytest.raises(DamagedEraseRequestError):
        read_request(row, set(namespaces))


def test_singleton_fallback_does_not_accept_keyless_row():
    # The request names the only subject, as a namespace erase does, but the row has no key.
    row = memory_row({"targets": [TARGET], "namespace": "g", "scoped_namespace": None})
    with pytest.raises(DamagedEraseRequestError):
        read_request(row, {"g"})


# --------------------------------------------------------------------- memory erase damage

@pytest.mark.parametrize(
    "payload, target_uuid",
    [
        pytest.param({"targets": [TARGET], "namespace": "g"}, TARGET, id="namespace-string"),
        pytest.param({"namespace": None}, TARGET, id="targets-absent"),
        pytest.param({"targets": [], "namespace": None}, TARGET, id="targets-empty"),
        pytest.param({"targets": [OTHER], "namespace": None}, TARGET, id="target-uuid-missing"),
        pytest.param({"targets": [TARGET], "namespace": None}, OTHER, id="target-uuid-other"),
    ],
)
def test_damaged_memory_request(payload, target_uuid):
    with pytest.raises(DamagedEraseRequestError):
        read_request(memory_row(payload, target_uuid=target_uuid), set())


# --------------------------------------------------------------------- namespace erase damage

@pytest.mark.parametrize(
    "group, namespaces, payload",
    [
        pytest.param(
            "g", {"g"}, {"targets": [], "namespace": "g", "mode": "bogus"}, id="mode-unknown"
        ),
        pytest.param("g", {"g"}, {"targets": [], "namespace": "g", "mode": 5}, id="mode-number"),
        pytest.param("g", {"g"}, {"targets": [], "namespace": "g", "mode": None}, id="mode-null"),
        pytest.param("g", {"g"}, {"targets": [], "namespace": "g", "mode": {}}, id="mode-object"),
        pytest.param(
            "g",
            {"g", "s"},
            {"targets": [], "scoped_namespace": "s"},
            id="no-group-two-subjects",
        ),
        pytest.param(
            "g", {"g"}, {"targets": [], "namespace": "other"}, id="group-not-a-subject"
        ),
        pytest.param(
            "g",
            {"g"},
            {"targets": [], "namespace": "g", "scoped_namespace": "s"},
            id="unexpected-scope",
        ),
        pytest.param(
            "g",
            {"g", "s"},
            {"targets": [], "namespace": "g", "scoped_namespace": "other"},
            id="scope-not-a-subject",
        ),
        pytest.param(
            "g",
            {"g", "s"},
            {"targets": [], "namespace": "s", "scoped_namespace": "g"},
            id="group-swapped-with-scope",
        ),
        pytest.param(
            "x",
            {"g"},
            {"targets": [], "namespace": "g", "scoped_namespace": None},
            id="inventory-mismatch",
        ),
    ],
)
def test_damaged_namespace_request(group, namespaces, payload):
    with pytest.raises(DamagedEraseRequestError):
        read_request(namespace_row(payload, group=group), set(namespaces))


# --------------------------------------------------------------------- healthy old shapes

@pytest.mark.parametrize(
    "payload, expected",
    [
        pytest.param(
            {"targets": [TARGET], "namespace": None},
            StoredRequest(None, None, "erase", None, (), False),
            id="single-target",
        ),
        pytest.param(
            {
                "targets": [TARGET, OTHER],
                "fence_uuids": [FENCE],
                "namespace": None,
                "caller_namespace": None,
            },
            StoredRequest(None, None, "erase", None, (FENCE,), False),
            id="with-fence-and-null-caller",
        ),
        pytest.param(
            {
                "targets": [TARGET, OTHER],
                "fence_uuids": [FENCE],
                "namespace": None,
                "caller_namespace": None,
                "namespace_keys": [],
            },
            StoredRequest(None, None, "erase", None, (FENCE,), False),
            id="with-empty-namespace-keys",
        ),
        pytest.param(
            {"targets": [TARGET], "namespace": None, "namespace_keys": None},
            StoredRequest(None, None, "erase", None, (), False),
            id="with-null-namespace-keys",
        ),
    ],
)
def test_healthy_old_memory_rows(payload, expected):
    assert read_request(memory_row(payload), set()) == expected


@pytest.mark.parametrize(
    "group, namespaces, payload, expected",
    [
        pytest.param(
            "g",
            {"g"},
            {"targets": [], "namespace": "g", "scoped_namespace": None, "member_count": 0},
            StoredRequest("g", None, "erase", None, (), False),
            id="single-subject",
        ),
        pytest.param(
            "g",
            {"g", "s"},
            {"targets": [], "namespace": "g", "scoped_namespace": "s", "member_count": 3},
            StoredRequest("g", "s", "erase", None, (), False),
            id="group-and-scope",
        ),
        pytest.param(
            "g",
            {"g"},
            {"targets": [], "namespace": "g", "scoped_namespace": "g", "member_count": 1},
            StoredRequest("g", "g", "erase", None, (), False),
            id="scope-equals-group",
        ),
        pytest.param(
            "g",
            {"g"},
            {
                "targets": [],
                "namespace": "g",
                "scoped_namespace": None,
                "member_count": 0,
                "mode": "erase",
            },
            StoredRequest("g", None, "erase", None, (), False),
            id="explicit-erase-mode",
        ),
        pytest.param(
            "g",
            {"g", "s"},
            {
                "targets": [],
                "namespace": "g",
                "scoped_namespace": "s",
                "member_count": 2,
                "mode": "reset",
            },
            StoredRequest("g", "s", "reset", None, (), False),
            id="reset-mode",
        ),
        pytest.param(
            "g",
            {"g"},
            {"targets": [], "scoped_namespace": None, "member_count": 0},
            StoredRequest("g", None, "erase", None, (), False),
            id="group-from-singleton-subject",
        ),
        pytest.param(
            "g",
            {"g"},
            {
                "targets": [],
                "namespace": "g",
                "scoped_namespace": None,
                "member_count": 0,
                "mode": "erase",
                "fence_uuids": [FENCE],
                "caller_namespace": " team ",
                "twin_missing": True,
            },
            StoredRequest("g", None, "erase", "team", (FENCE,), True),
            id="all-present-keys",
        ),
        pytest.param(
            "team:alpha",
            {"team:alpha", "team:beta"},
            {
                "targets": [],
                "namespace": "team:alpha",
                "scoped_namespace": "team:beta",
                "member_count": 2,
            },
            StoredRequest("team:alpha", "team:beta", "erase", None, (), False),
            id="colon-in-namespace",
        ),
    ],
)
def test_healthy_namespace_rows(group, namespaces, payload, expected):
    assert read_request(namespace_row(payload, group=group), set(namespaces)) == expected


@pytest.mark.parametrize(
    "stored, expected",
    [(None, None), ("", "default"), (" team ", "team"), ("team", "team")],
)
def test_caller_namespace_is_normalized(stored, expected):
    payload = {"targets": [TARGET], "namespace": None, "caller_namespace": stored}
    assert read_request(memory_row(payload), set()).caller_namespace == expected


# --------------------------------------------------------------------- inventory_scope

@pytest.mark.parametrize(
    "row, namespaces, expected",
    [
        pytest.param({}, set(), (None, None), id="empty-inventory"),
        pytest.param(
            {"target_key": f"{NAMESPACE_KEY_PREFIX}g"}, set(), (None, None), id="key-only-inventory"
        ),
        pytest.param(
            {"target_key": f"{NAMESPACE_KEY_PREFIX}g"},
            {"g"},
            ("g", None),
            id="single-subject",
        ),
        pytest.param(
            {"target_key": f"{NAMESPACE_KEY_PREFIX}g"},
            {"g", "s"},
            ("g", "s"),
            id="group-and-scope",
        ),
        pytest.param(
            {"target_key": f"{NAMESPACE_KEY_PREFIX}team:alpha"},
            {"team:alpha", "team:beta"},
            ("team:alpha", "team:beta"),
            id="colon-in-group-and-scope",
        ),
        pytest.param(
            {"target_key": f"{NAMESPACE_KEY_PREFIX}team:alpha"},
            {"team:alpha", "beta"},
            ("team:alpha", "beta"),
            id="colon-not-split",
        ),
        pytest.param({"target_key": None}, {"g"}, ("g", None), id="fallback-single-subject"),
        pytest.param(
            {"target_key": f"{NAMESPACE_KEY_PREFIX}"},
            {"g"},
            ("g", None),
            id="fallback-empty-rest",
        ),
        pytest.param(
            {"target_key": "erasure:other:g"}, {"g"}, ("g", None), id="fallback-other-prefix"
        ),
        pytest.param(
            {"target_key": 7}, {"g"}, ("g", None), id="fallback-number-key"
        ),
        pytest.param(
            {"target_key": None, "request_json": "not json"},
            {"g"},
            ("g", None),
            id="request-ignored",
        ),
        pytest.param(
            {
                "target_key": f"{NAMESPACE_KEY_PREFIX}g",
                "request_json": json.dumps({"namespace": "s", "scoped_namespace": "g"}),
            },
            {"g", "s"},
            ("g", "s"),
            id="request-scope-ignored",
        ),
    ],
)
def test_inventory_scope(row, namespaces, expected):
    assert inventory_scope(row, set(namespaces)) == expected


@pytest.mark.parametrize(
    "row, namespaces",
    [
        pytest.param({"target_key": None}, {"g", "s"}, id="no-group-two-subjects"),
        pytest.param(
            {"target_key": f"{NAMESPACE_KEY_PREFIX}g"}, {"s"}, id="group-not-a-subject"
        ),
        pytest.param(
            {"target_key": f"{NAMESPACE_KEY_PREFIX}g"},
            {"g", "s", "x"},
            id="two-other-subjects",
        ),
        pytest.param(
            {"target_key": f"{NAMESPACE_KEY_PREFIX}x"}, {"g", "s"}, id="unknown-group"
        ),
    ],
)
def test_inventory_scope_mismatch(row, namespaces):
    with pytest.raises(ValueError, match="namespace inventory does not match the row"):
        inventory_scope(row, set(namespaces))


# --------------------------------------------------------------------- error carries no stored text

def test_error_takes_no_arguments_and_carries_fixed_text():
    error = DamagedEraseRequestError()
    assert str(error) == DAMAGED_REQUEST
    assert error.args == (DAMAGED_REQUEST,)
    with pytest.raises(TypeError):
        DamagedEraseRequestError("stored text")


@pytest.mark.parametrize(
    "row, namespaces",
    [
        pytest.param(
            memory_row({"targets": [SECRET], "namespace": SECRET}),
            set(),
            id="memory-namespace-string",
        ),
        pytest.param(
            memory_row({"targets": [SECRET], "namespace": None, "fence_uuids": [SECRET, ""]}),
            set(),
            id="memory-fence-empty-item",
        ),
        pytest.param(
            raw_row(f"not json {SECRET}", target_key=f"{NAMESPACE_KEY_PREFIX}g", target_uuid=None),
            {"g"},
            id="unparseable-json",
        ),
        pytest.param(
            namespace_row({"targets": [], "namespace": SECRET, "mode": SECRET}, group=SECRET),
            {SECRET},
            id="namespace-mode",
        ),
        pytest.param(
            namespace_row({"targets": [], "namespace": SECRET, "scoped_namespace": None}),
            {"g"},
            id="namespace-group",
        ),
        pytest.param(
            namespace_row(
                {"targets": [], "namespace": "g", "scoped_namespace": None}, group=SECRET
            ),
            {"g"},
            id="inventory-mismatch",
        ),
    ],
)
def test_error_message_never_carries_stored_text(row, namespaces):
    with pytest.raises(DamagedEraseRequestError) as excinfo:
        read_request(row, set(namespaces))
    assert str(excinfo.value) == DAMAGED_REQUEST
    assert SECRET not in str(excinfo.value)
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None or excinfo.value.__suppress_context__
