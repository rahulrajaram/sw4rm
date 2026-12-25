"""The Elixir binding check must notice lost or renumbered canonical fields."""
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import check_elixir_proto_drift as drift  # noqa: E402

FIELDS = [
    pytest.param('Sw4rm.Proto.Registry.HeartbeatRequest', 'health', id='map'),
    pytest.param('Sw4rm.Proto.Registry.HeartbeatRequest', 'agent_id', id='scalar'),
]


def _failures(bindings):
    failures = []
    drift.check_canonical(bindings, failures)
    return failures


@pytest.mark.parametrize(('module', 'field'), FIELDS)
def test_dropped_and_renumbered_fields_are_reported(module, field):
    bindings = drift.parse_bindings()
    assert _failures(bindings) == []
    number = bindings[module].pop(field)
    assert any(f'missing field {field}' in failure for failure in _failures(bindings))
    bindings[module][field] = number + 50
    assert any(f'field {field} number {number + 50}' in failure for failure in _failures(bindings))
