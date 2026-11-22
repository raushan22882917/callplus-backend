"""The signature a carrier stream carries so the realtime gateway can tell a real call from a stranger."""

from types import SimpleNamespace

from app.services import stream_auth

CALL_ID = "11111111-2222-3333-4444-555555555555"


def test_signature_matches_the_gateway_vector(monkeypatch):
    # The same vector is pinned in apps/realtime/internal/session/streamauth_test.go.
    monkeypatch.setattr(
        stream_auth, "get_settings", lambda: SimpleNamespace(internal_service_token="unit-test-internal-token-123456")
    )
    params = stream_auth.stream_params(CALL_ID, now=1700000000)
    assert params == {
        "exp": "1700000600",
        "sig": "77c12312149002b2a1419be4d8875dcb56e85797680f36e1d51926c99eb28c7e",
    }


def test_signature_is_bound_to_the_call():
    assert stream_auth.stream_params(CALL_ID, now=1)["sig"] != stream_auth.stream_params("other", now=1)["sig"]
