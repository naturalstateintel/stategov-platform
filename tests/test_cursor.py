import pytest

from legtrack_platform.cursor import decode_diff_cursor, encode_diff_cursor


def test_roundtrip():
    encoded = encode_diff_cursor(18342)
    assert decode_diff_cursor(encoded) == 18342


def test_decode_none_returns_none():
    assert decode_diff_cursor(None) is None
    assert decode_diff_cursor("") is None


def test_decode_garbage_raises():
    with pytest.raises(ValueError):
        decode_diff_cursor("not-base64-json")


def test_decode_wrong_shape_raises():
    import base64, json
    bad = base64.urlsafe_b64encode(json.dumps({"foo": 1}).encode()).decode()
    with pytest.raises(ValueError):
        decode_diff_cursor(bad)
