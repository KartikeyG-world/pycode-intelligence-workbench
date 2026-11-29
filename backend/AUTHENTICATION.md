# OIDC authentication configuration

Analysis submission and history endpoints require an OIDC access token:

`Authorization: Bearer <access-token>`

Configure the backend with these environment variables:

- `OIDC_ISSUER`: exact expected `iss` claim.
- `OIDC_AUDIENCE`: expected API audience in the token's `aud` claim.
- `OIDC_JWKS_URL`: provider JWKS endpoint used to verify JWT signatures.
- `ENVIRONMENT`: use `production` in production.
- `AUTH_LOCAL_DEV_ENABLED`: defaults to `false`; only opt in for local development or tests. The mode is rejected in production.

The API verifies JWT signatures against the configured JWKS and validates the
issuer, audience, expiration, issued-at timestamp, and required claims. Accounts
are keyed by the immutable `(iss, sub)` pair; email is only profile metadata.

The frontend exports `setAccessTokenProvider(async () => accessToken)` from
`@/lib/api`. Register a getter backed by the access-token API of the OIDC client
chosen by the host application. This keeps the integration provider-agnostic.

Run `alembic upgrade head` from `backend/` after configuring `DATABASE_URL`.
The migration intentionally leaves legacy records ownerless. Ownerless history
is not returned to authenticated users and is never assigned to the first user
who signs in.
