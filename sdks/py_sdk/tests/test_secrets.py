"""Secrets stay out of text that ends up in logs, and damage is reported."""

import json
import traceback

import pytest

from sw4rm.secrets.backends.file_backend import FileBackend
from sw4rm.secrets.errors import SecretBackendError
from sw4rm.secrets.types import Scope, SecretKey, SecretValue

MARKER = "marker-secret-value"


def test_secret_value_is_not_in_its_text_form():
    value = SecretValue(MARKER)
    assert value.value == MARKER
    assert MARKER not in f"{value} {value!r} {[value]}"


@pytest.mark.parametrize("content", [
    b'{"global": {"a": "marker-secret-value"',
    b'"marker-secret-value"',
    b"[]",
    b'{"global": ["marker-secret-value"]}',
    b'{"global": {"a": 1}}',
    b"\xff marker-secret-value",
])
def test_damaged_file_is_a_typed_error_that_hides_the_contents(tmp_path, content):
    path = tmp_path / "secrets.json"
    path.write_bytes(content)
    backend = FileBackend(path)
    key = SecretKey("a")
    for call in (
        lambda: backend.get(Scope(None), key),
        lambda: backend.set(Scope(None), key, SecretValue("new")),
        lambda: backend.list(),
    ):
        with pytest.raises(SecretBackendError) as caught:
            call()
        assert MARKER not in "".join(traceback.format_exception(
            type(caught.value), caught.value, caught.value.__traceback__
        ))
    assert path.read_bytes() == content


@pytest.mark.parametrize("text", ["", "two\nlines", "e\u0301 \U0001f600 \u4e2d"])
def test_values_survive_the_file(tmp_path, text):
    path = tmp_path / "secrets.json"
    FileBackend(path).set(Scope("hive"), SecretKey("a.b"), SecretValue(text))
    assert FileBackend(path).get(Scope("hive"), SecretKey("a.b")) == text
    assert json.loads(path.read_text(encoding="utf-8")) == {"hive": {"a.b": text}}
