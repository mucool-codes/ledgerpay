import pytest

from tests.merchant_server.signing import SignatureError, sign, verify

SECRET = "whsec_test"
BODY = b'{"event_id":"evt_1"}'


def test_valid_signature_roundtrip() -> None:
    header = sign(SECRET, BODY, timestamp=1_000)
    assert verify(SECRET, BODY, header, now=1_010) == 1_000


def test_known_vector() -> None:
    # Value produced outside Python:
    #   printf '1000.{"event_id":"evt_1"}' | openssl dgst -sha256 -hmac whsec_test
    expected = "t=1000,v1=e0e15bd2d17531281469a80c6fb1f9b4025966c04ddd85f20d40d43a372b5b9c"
    assert sign(SECRET, BODY, 1_000) == expected


@pytest.mark.parametrize(
    ("header", "code"),
    [
        (None, "missing_signature"),
        ("", "missing_signature"),
        ("garbage", "malformed_signature"),
        ("t=abc,v1=00", "malformed_signature"),
        ("t=1000", "malformed_signature"),
        ("t=1000,v1=" + "0" * 64, "bad_signature"),
    ],
)
def test_bad_headers(header: str | None, code: str) -> None:
    with pytest.raises(SignatureError) as exc:
        verify(SECRET, BODY, header, now=1_000)
    assert exc.value.code == code


def test_tampered_body_and_wrong_secret_fail() -> None:
    header = sign(SECRET, BODY, 1_000)
    with pytest.raises(SignatureError):
        verify(SECRET, BODY + b" ", header, now=1_000)
    with pytest.raises(SignatureError):
        verify("other", BODY, header, now=1_000)


def test_replay_older_than_five_minutes_is_rejected() -> None:
    header = sign(SECRET, BODY, 1_000)
    assert verify(SECRET, BODY, header, now=1_300) == 1_000  # exactly 5 min: still ok
    with pytest.raises(SignatureError) as exc:
        verify(SECRET, BODY, header, now=1_301)
    assert exc.value.code == "timestamp_too_old"
