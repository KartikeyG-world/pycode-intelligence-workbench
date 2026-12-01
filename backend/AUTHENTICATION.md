# OIDC authentication configuration

Analysis submission and history endpoints require an OIDC access token:

`Authorization: Bearer <access-token>`

Configure the backend with these environment variables:

- `OIDC_ISSUER`: exact expected `iss` claim.
- `OIDC_AUDIENCE`: expected API audience in the token's `aud` claim.
- `OIDC_JWKS_URL`: provider JWKS endpoint used to verify JWT signatures.
- `ENVIRONMENT`: use `production` in production.
- `AUTH_LOCAL_DEV_ENABLED`: defaults to `false`; only opt in when `ENVIRONMENT` is exactly `local`, `development`, or `test`. Staging and production are not permitted.

The API verifies JWT signatures against the configured JWKS and validates the
issuer, audience, expiration, issued-at timestamp, and required claims. Accounts
are keyed by the immutable `(iss, sub)` pair; email is only profile metadata.
Analysis submission, history list/detail/delete, and both history comparison
routes require authentication. Every referenced submission in a comparison
must belong to the authenticated user; inaccessible and missing records return
not-found responses. Project associations are checked against the same owner.

The frontend exports `setAccessTokenProvider(async () => accessToken)` from
`@/lib/api`. The host application must register a getter backed by the selected
OIDC client's access-token API before making protected requests. This repository
does not select or initialize a vendor-specific OIDC SDK; protected requests
fail closed until the host application performs this registration.

Run `alembic upgrade head` from `backend/` after configuring `DATABASE_URL`.
The migration intentionally leaves legacy records ownerless. Ownerless history
is not returned to authenticated users and is never assigned to the first user
who signs in.
