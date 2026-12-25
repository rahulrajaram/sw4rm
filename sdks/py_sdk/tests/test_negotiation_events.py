import pytest

from sw4rm.negotiation_events import decode_b64


def test_damaged_base64_is_an_error_and_not_other_bytes():
    assert decode_b64("aGk=") == b"hi"
    for text in ("aGk", "a!Gk="):
        with pytest.raises(ValueError):
            decode_b64(text)
