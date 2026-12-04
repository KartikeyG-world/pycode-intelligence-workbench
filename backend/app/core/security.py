from functools import lru_cache
from typing import Any

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import PyJWKClient
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.database import get_db
from app.models.models import User

_bearer = HTTPBearer(auto_error=False)


@lru_cache(maxsize=4)
def _jwks_client(url: str) -> PyJWKClient:
    return PyJWKClient(url, cache_keys=True)


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="A valid OIDC bearer access token is required.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> User:
    """Validate a provider-issued JWT and resolve the stable (issuer, subject) user."""
    if credentials is None:
        # Shared local identity is permitted only in explicitly opted-in local/test
        # environments. In particular, "development" is not an allowed deployment
        # environment because it is also commonly used by hosted preview systems.
        environment = settings.ENVIRONMENT.strip().lower()
        if settings.AUTH_LOCAL_DEV_ENABLED and environment in {"local", "test"}:
            issuer, subject, email = "urn:local-development", "local-developer", None
        else:
            raise _unauthorized()
    else:
        if not (settings.OIDC_ISSUER and settings.OIDC_AUDIENCE and settings.OIDC_JWKS_URL):
            raise HTTPException(status_code=503, detail="OIDC authentication is not configured.")
        try:
            signing_key = _jwks_client(settings.OIDC_JWKS_URL).get_signing_key_from_jwt(credentials.credentials)
            claims: dict[str, Any] = jwt.decode(
                credentials.credentials,
                signing_key.key,
                algorithms=["RS256", "ES256"],
                audience=settings.OIDC_AUDIENCE,
                issuer=settings.OIDC_ISSUER,
                options={"require": ["exp", "iat", "iss", "sub", "aud"]},
            )
            issuer, subject = claims["iss"], claims["sub"]
            email = claims.get("email")
            if issuer != settings.OIDC_ISSUER or not isinstance(subject, str) or not subject.strip():
                raise _unauthorized()
        except HTTPException:
            raise
        except Exception as exc:
            raise _unauthorized() from exc

    user = db.query(User).filter(User.oidc_issuer == issuer, User.oidc_subject == subject).first()
    if user is None:
        user = User(oidc_issuer=issuer, oidc_subject=subject, email=email)
        db.add(user)
        try:
            db.commit()
            db.refresh(user)
        except Exception:
            db.rollback()
            # Handle simultaneous first logins without changing identity semantics.
            user = db.query(User).filter(User.oidc_issuer == issuer, User.oidc_subject == subject).first()
            if user is None:
                raise
    elif email and user.email != email:
        user.email = email
        db.commit()
    return user
