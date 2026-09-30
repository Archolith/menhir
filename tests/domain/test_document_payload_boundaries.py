"""Root-owned adversarial checks for host-bound immutable payload validation."""
from dataclasses import FrozenInstanceError
from types import MappingProxyType

import pytest

from menhir.domain.document_payload import (
    MAX_CANONICAL_PAYLOAD_BYTES, PayloadSchema, PayloadSchemaRegistry,
    canonical_payload_bytes, freeze_payload, payload_from_bytes,
)


def test_canonical_bytes_freeze_and_roundtrip_nested_non_ascii():
    raw = {'z':[{'quoted':'\U0001f680 e\u0301\r\n'}], 'a':True}
    frozen = freeze_payload(raw)
    encoded = canonical_payload_bytes(frozen)
    assert encoded == '{"a":true,"z":[{"quoted":"\U0001f680 e\u0301\\r\\n"}]}'.encode('utf-8')
    assert payload_from_bytes(encoded) == frozen
    raw['z'][0]['quoted'] = 'later caller mutation'
    assert frozen['z'][0]['quoted'] == '\U0001f680 e\u0301\r\n'
    with pytest.raises(TypeError):
        frozen['z'][0]['quoted'] = 'mutation'


@pytest.mark.parametrize('operation', [freeze_payload, canonical_payload_bytes,
    lambda p: PayloadSchemaRegistry((PayloadSchema('record','1.0.0',lambda p:None),)).validate('record','1.0.0',p)])
def test_utf8_byte_limit_applies_before_acceptance(operation):
    with pytest.raises(ValueError):
        operation({'s':'\u20ac'*(MAX_CANONICAL_PAYLOAD_BYTES//3+1)})


def test_oversized_wire_whitespace_and_excessively_deep_json_refused():
    with pytest.raises(ValueError):
        payload_from_bytes(b' '*MAX_CANONICAL_PAYLOAD_BYTES+b'{}')
    with pytest.raises(ValueError):
        payload_from_bytes(b'{"x":'+b'['*2000+b'0'+b']'*2000+b'}')


@pytest.mark.parametrize('raw',[b'{"x":1,"x":2}',b'{"x":{"n":1,"n":2}}',b'{"x":1e9999}',b'{"x":"\\ud800"}',b'[]'])
def test_noncanonical_or_nonrepresentable_values_refused(raw):
    with pytest.raises((TypeError,ValueError)):
        payload_from_bytes(raw)


def test_schema_version_newline_and_registry_rebinding_refused():
    with pytest.raises(ValueError):
        PayloadSchema('kind','1.0.0\n',lambda payload:None)
    registry = PayloadSchemaRegistry((PayloadSchema('kind','1.0.0',lambda payload:None),))
    with pytest.raises((AttributeError,FrozenInstanceError)):
        registry._index = MappingProxyType({})
    assert registry.validate('kind','1.0.0',{'x':[1]})['x'] == (1,)


def test_callback_cannot_replace_or_mutate_payload():
    def mutate(payload):
        payload['nested']['x'] = 3
    registry = PayloadSchemaRegistry((PayloadSchema('kind','1.0.0',mutate),))
    caller = {'nested':{'x':2}}
    with pytest.raises(TypeError):
        registry.validate('kind','1.0.0',caller)
    assert caller == {'nested':{'x':2}}
    registry = PayloadSchemaRegistry((PayloadSchema('kind','1.0.0',lambda p:dict(p)),))
    with pytest.raises(ValueError):
        registry.validate('kind','1.0.0',caller)
