from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.security import HTTPAuthorizationCredentials

from app.core.config import settings
from app.core.security import get_current_user


@pytest.fixture
def oidc_keys():
    trusted = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    untrusted = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return trusted, untrusted


def _token(private_key, **overrides):
    now = datetime.now(timezone.utc)
    claims = {
        "iss": "https://issuer.example.test/",
        "sub": "subject-123",
        "aud": "pycode-api",
        "iat": now,
        "exp": now + timedelta(minutes=5),
        "email": "person@example.test",
    }
    claims.update(overrides)
    return jwt.encode(claims, private_key, algorithm="RS256")


def _configure_oidc(monkeypatch, trusted_key, issuer="https://issuer.example.test/", audience="pycode-api"):
    monkeypatch.setattr(settings, "OIDC_ISSUER", issuer)
    monkeypatch.setattr(settings, "OIDC_AUDIENCE", audience)
    monkeypatch.setattr(settings, "OIDC_JWKS_URL", "https://issuer.example.test/.well-known/jwks.json")
    monkeypatch.setattr(settings, "AUTH_LOCAL_DEV_ENABLED", False)
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")

    class FakeJwksClient:
        def get_signing_key_from_jwt(self, token):
            return SimpleNamespace(key=trusted_key.public_key())

    monkeypatch.setattr("app.core.security._jwks_client", lambda _url: FakeJwksClient())


def test_valid_signed_oidc_token_resolves_stable_user(
    db_session, monkeypatch, oidc_keys
):
    trusted_key, _ = oidc_keys
    _configure_oidc(monkeypatch, trusted_key)
    token = _token(trusted_key)

    user = get_current_user(
        credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials=token),
        db=db_session,
    )

    assert user.oidc_issuer == "https://issuer.example.test/"
    assert user.oidc_subject == "subject-123"
    assert user.email == "person@example.test"


@pytest.mark.parametrize(
    "token_overrides,sign_with_untrusted",
    [
        ({"exp": datetime.now(timezone.utc) - timedelta(minutes=1)}, False),
        ({"iss": "https://wrong-issuer.example.test/"}, False),
        ({"aud": "wrong-api"}, False),
        ({}, True),
    ],
    ids=["expired-token", "wrong-issuer", "wrong-audience", "invalid-signature"],
)
def test_invalid_oidc_tokens_are_rejected(
    db_session, monkeypatch, oidc_keys, token_overrides, sign_with_untrusted
):
    trusted_key, untrusted_key = oidc_keys
    _configure_oidc(monkeypatch, trusted_key)
    token = _token(untrusted_key if sign_with_untrusted else trusted_key, **token_overrides)

    with pytest.raises(Exception) as error:
        get_current_user(
            credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials=token),
            db=db_session,
        )

    # The auth dependency intentionally normalizes token-validation failures to 401.
    assert getattr(error.value, "status_code", None) == 401


@pytest.mark.parametrize("environment", ["development", "staging", "production"])
def test_local_identity_is_rejected_outside_explicit_local_and_test_environments(
    db_session, monkeypatch, environment
):
    monkeypatch.setattr(settings, "AUTH_LOCAL_DEV_ENABLED", True)
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)

    with pytest.raises(Exception) as error:
        get_current_user(credentials=None, db=db_session)

    assert getattr(error.value, "status_code", None) == 401


@pytest.mark.parametrize("environment", ["local", "test"])
def test_local_identity_requires_explicit_opt_in_in_allowed_environments(
    db_session, monkeypatch, environment
):
    monkeypatch.setattr(settings, "AUTH_LOCAL_DEV_ENABLED", True)
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)

    user = get_current_user(credentials=None, db=db_session)

    assert user.oidc_issuer == "urn:local-development"
    assert user.oidc_subject == "local-developer"
