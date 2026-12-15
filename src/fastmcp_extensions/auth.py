# Copyright (c) 2025 Airbyte, Inc., all rights reserved.
"""Reusable auth-provider factory for headless and interactive MCP auth.

This module makes it easy for a FastMCP server to accept **both** interactive
OAuth clients (humans in a browser) and **headless** clients (CI jobs, agents)
on the same deployment, without the fragility of storing and rotating refresh
tokens.

## The two client shapes

- **Interactive** clients use the Authorization Code + PKCE flow via an
  `OIDCProxy`. This requires a browser and human consent.
- **Headless** clients (agents, CI) cannot open a browser. Instead they mint a
  short-lived access token themselves using the OAuth 2.0 **client credentials
  grant** (`client_id` + `client_secret` → bearer token) and send it as an
  `Authorization: Bearer <token>` header. The server only has to *verify* that
  token — via `JWTVerifier` (validate a JWT against the issuer's JWKS) or
  `IntrospectionTokenVerifier` (RFC 7662 introspection for opaque tokens).

Because a headless client re-mints its access token on demand from stable
client credentials, there is **no long-lived refresh token to persist or
rotate** — so two copies of an agent can never invalidate each other's tokens.

## Combining both

`build_mcp_auth` assembles the configured pieces into a single FastMCP
`AuthProvider`. When both an interactive server (`OIDCProxy`) and one or more
headless verifiers are configured, they are combined with `MultiAuth` so a
single deployment serves both audiences.

`jwt` also accepts a *sequence* of `JWTAuthConfig`s, producing one verifier
per entry — the multi-realm pattern for trusting several issuers at once. A
common pairing is an application-token realm (client-credentials tokens, no
`azp` expectations) plus a user-token realm pinned with
`allowed_client_ids`, so only JWTs from the allowlisted interactive clients
(e.g. `azp: "my-webapp"`) are accepted — see
`ClientAllowlistJWTVerifier`.

## Minting tokens (client side / hybrid server side)

`fetch_client_credentials_token` performs the client credentials grant against
a token endpoint and returns the access token. Headless clients use it to mint
their own bearer token. A server can also use it to implement the "hybrid" path
where it accepts raw `client_id`/`client_secret` and does the exchange itself.

## Example

```python
from fastmcp_extensions import build_mcp_auth, JWTAuthConfig, OIDCAuthConfig

auth = build_mcp_auth(
    # Interactive humans (optional):
    oidc=OIDCAuthConfig(
        config_url="https://idp.example/.well-known/openid-configuration",
        client_id="mcp-web",
        client_secret="...",
        base_url="https://mcp.example",
    ),
    # Headless agents / CI (optional):
    jwt=JWTAuthConfig(
        jwks_uri="https://idp.example/.well-known/jwks.json",
        issuer="https://idp.example/",
        audience="mcp-api",
    ),
)
app = mcp_server(display_name="my-server", auth=auth)
```
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx
from fastmcp.server.auth import (
    AccessToken,
    AuthProvider,
    MultiAuth,
    TokenVerifier,
)
from fastmcp.server.auth.oidc_proxy import OIDCProxy
from fastmcp.server.auth.providers.introspection import IntrospectionTokenVerifier
from fastmcp.server.auth.providers.jwt import JWTVerifier, StaticTokenVerifier
from key_value.aio.protocols.key_value import AsyncKeyValue

logger = logging.getLogger(__name__)

DEFAULT_CLIENT_CREDENTIALS_TIMEOUT_SECONDS = 30

SUPPORTED_CLIENT_AUTH_METHODS = ("client_secret_post", "client_secret_basic")


@dataclass(kw_only=True)
class OIDCAuthConfig:
    """Config for the interactive Authorization Code + PKCE flow (`OIDCProxy`).

    Use this for browser-based MCP clients that authenticate a human. `base_url`
    is the public base URL of the MCP server (used for OAuth redirect
    callbacks); it is required by `OIDCProxy`, either here or via the
    `base_url` argument to `build_mcp_auth`.
    """

    config_url: str
    client_id: str
    client_secret: str | None = None
    base_url: str | None = None
    audience: str | None = None
    required_scopes: list[str] | None = None
    enable_cimd: bool = False
    """Whether to advertise and accept the Client ID Metadata Document (CIMD)
    flow, in which a client passes a URL as its `client_id` and the server
    fetches that document to resolve the client.

    Defaults to `False`. CIMD is an experimental extension to Dynamic Client
    Registration (DCR): when enabled, `OIDCProxy` advertises
    `client_id_metadata_document_supported: true`, and compliant clients (e.g.
    Goose Desktop) will send a URL `client_id` instead of registering via DCR.
    On a proxied MCP deployment (e.g. Cloud Run behind a path-stripping load
    balancer), resolving the synthetic CIMD client — which has no fixed
    redirect URIs — fails and the `/authorize` request returns HTTP 500
    (observed regardless of the OAuth-proxy storage backend), so the
    advertised capability is a trap for those clients. Leaving CIMD off makes
    them fall back to DCR (`/register`), which is the mandated baseline and
    works on those deployments. Mirrors `OIDCProxy(enable_cimd=...)`, whose own
    default is `True`.
    """
    forward_resource: bool = False
    """Whether to forward the client's RFC 8707 `resource` indicator to the
    upstream IdP token request.

    MCP clients send `resource=<this MCP server's URL>` so the issued token is
    audience-bound to the MCP server. `OIDCProxy` swaps that MCP-facing token
    for the **upstream** access token and exposes the upstream token to tools
    (via `get_access_token`), which servers then reuse as the bearer for
    downstream first-party APIs. If the `resource` indicator is forwarded, the
    upstream IdP narrows the upstream token's audience to the MCP server, and
    the downstream API rejects it (`401`).

    Defaults to `False` so the upstream token keeps its default audience and
    stays valid for downstream API calls — the token-reuse pattern this factory
    is built for. Set to `True` only when the upstream token is never reused
    downstream and strict per-resource audience binding is required. Mirrors
    `OIDCProxy(forward_resource=...)`, whose own default is `True`.
    """
    require_authorization_consent: bool | Literal["external"] = True
    """Whether `OIDCProxy` shows its own consent screen before handing off to
    the upstream IdP.

    The built-in screen is generic FastMCP chrome — it renders the server's
    `name`, `icons[0]`, and `website_url`, and nothing else is themeable. When
    the upstream IdP already collects consent on its own branded login page,
    leaving this at `True` shows the user two consent prompts in a row, the
    first of which looks nothing like the product they are signing in to.

    Set to `"external"` when consent lives upstream, normally together with
    `extra_authorize_params={"prompt": "consent"}` so the IdP actually prompts
    instead of silently reusing an existing browser session. `"external"` and
    `False` both skip the screen, but `False` logs a warning on every startup
    because it reads as "no consent collected anywhere"; `"external"` records
    that consent simply moved to the IdP. Mirrors
    `OIDCProxy(require_authorization_consent=...)` and keeps its default of
    `True`. FastMCP 3.4 added a third value, `"remember"`, which is not typed
    here because the supported FastMCP range starts before it existed.
    """
    extra_authorize_params: dict[str, str] | None = None
    """Extra query parameters to forward to the upstream IdP's authorization
    endpoint.

    Covers provider-specific behavior the OAuth flow itself does not model —
    `{"prompt": "consent"}` to force the IdP's login/consent page rather than a
    silent re-auth against an existing session, or `{"access_type": "offline"}`
    to ask for a refresh token. Mirrors
    `OIDCProxy(extra_authorize_params=...)`, whose own default is `None`.
    """
    client_storage: AsyncKeyValue | None = None
    """Durable backend for `OIDCProxy`'s OAuth state (upstream access + refresh
    tokens, JTI mappings, and dynamic client registrations).

    `OIDCProxy` defaults to an in-process store, so its refresh tokens are lost
    on restart and are not shared across replicas — every restart or scale event
    forces interactive users to re-authenticate. Supplying a shared, durable,
    encrypted `key_value.aio.protocols.key_value.AsyncKeyValue` (e.g. a
    Fernet-wrapped Firestore store) makes long-lived sessions survive restarts
    and work across replicas. Leave `None` to keep `OIDCProxy`'s default
    in-memory behavior (fine for single-instance local dev). This library stays
    backend-agnostic: the caller constructs the store and injects it here, so
    all backend-specific config (project, database, encryption) lives in the
    deployment, never in this library.
    """
    proxy_factory: Callable[..., OIDCProxy] | None = None
    """Callable that constructs the proxy in place of `OIDCProxy` itself.

    `build_mcp_auth` maps this config into `OIDCProxy` constructor kwargs and
    then calls `(proxy_factory or OIDCProxy)(**kwargs)`, so the factory
    receives exactly what the stock proxy would have and must return an
    `OIDCProxy` (normally an instance of a subclass). Use it when a deployment
    has to change proxy *behavior* — the `authorize` redirect, extra routes,
    per-request upstream endpoints, the token verifier — rather than a
    constructor setting, while still getting the kwarg mapping,
    `client_storage` handling, and `MultiAuth` assembly this factory provides.
    Typically a `functools.partial` of the subclass that binds its own extra
    keyword-only arguments. Leave `None` to construct a stock `OIDCProxy`.
    """


@dataclass(kw_only=True)
class JWTAuthConfig:
    """Config for headless verification of JWT bearer tokens (`JWTVerifier`).

    Provide either `jwks_uri` (fetch the issuer's public keys dynamically) or a
    static `public_key`. `issuer` and `audience` are validated against the
    token's claims when set. This is the recommended headless path: the client
    mints a JWT via the client credentials grant and the server verifies it
    with no shared state.
    """

    jwks_uri: str | None = None
    public_key: str | None = None
    issuer: str | None = None
    audience: str | None = None
    algorithm: str | None = None
    required_scopes: list[str] | None = None
    base_url: str | None = None
    allowed_client_ids: frozenset[str] | None = None
    """Optional `azp` allowlist: tokens must carry an allowlisted `azp` claim.

    Use for user/session tokens from an interactive client rather than
    client-credentials app tokens — OIDC user tokens carry the issuing
    client in `azp` while `aud` varies per client. When set, the verifier is
    a `ClientAllowlistJWTVerifier`.
    """

    def __post_init__(self) -> None:
        if not self.jwks_uri and not self.public_key:
            raise ValueError(
                "JWTAuthConfig requires either 'jwks_uri' or 'public_key'."
            )
        if self.allowed_client_ids is not None and not self.allowed_client_ids:
            raise ValueError(
                "JWTAuthConfig 'allowed_client_ids' must not be empty "
                "(an empty allowlist rejects every token)."
            )


@dataclass(kw_only=True)
class IntrospectionAuthConfig:
    """Config for headless verification of opaque tokens via RFC 7662.

    Use this when the issuer hands out opaque (non-JWT) access tokens; the
    server calls the introspection endpoint to validate them. `client_id` /
    `client_secret` authenticate the server to that endpoint.
    """

    introspection_url: str
    client_id: str
    client_secret: str
    client_auth_method: Literal["client_secret_basic", "client_secret_post"] = (
        "client_secret_basic"
    )
    required_scopes: list[str] | None = None
    cache_ttl_seconds: int | None = None


class ClientAllowlistJWTVerifier(JWTVerifier):
    """`JWTVerifier` that additionally requires the token's `azp` to be allowlisted.

    OIDC user/session tokens (e.g. Keycloak) carry the issuing client in
    `azp` while their `aud` varies per client, so issuer + signature alone
    cannot pin *which* clients' user tokens are trusted — the `azp`
    allowlist is how deployments express that pin.
    """

    def __init__(
        self,
        *,
        allowed_client_ids: frozenset[str],
        jwks_uri: str | None = None,
        public_key: str | bytes | None = None,
        issuer: str | list[str] | None = None,
        audience: str | list[str] | None = None,
        algorithm: str | None = None,
        base_url: str | None = None,
        required_scopes: list[str] | None = None,
    ) -> None:
        """Same parameters as `JWTVerifier`, plus the `azp` allowlist."""
        if not allowed_client_ids:
            raise ValueError(
                "ClientAllowlistJWTVerifier requires a non-empty 'allowed_client_ids' "
                "(an empty allowlist rejects every token)."
            )
        super().__init__(
            jwks_uri=jwks_uri,
            public_key=public_key,
            issuer=issuer,
            audience=audience,
            algorithm=algorithm,
            base_url=base_url,
            required_scopes=required_scopes,
        )
        self.allowed_client_ids = allowed_client_ids

    async def verify_token(self, token: str) -> AccessToken | None:
        """Verify signature/claims, then require an allowlisted `azp`."""
        access = await super().verify_token(token)
        if access is None:
            return None
        azp = access.claims.get("azp")
        if not isinstance(azp, str) or azp not in self.allowed_client_ids:
            logger.info("Bearer token rejected: azp %r not in allowlist", azp)
            return None
        return access


def _build_jwt_verifier(config: JWTAuthConfig) -> JWTVerifier:
    if config.allowed_client_ids is not None:
        return ClientAllowlistJWTVerifier(
            allowed_client_ids=config.allowed_client_ids,
            public_key=config.public_key,
            jwks_uri=config.jwks_uri,
            issuer=config.issuer,
            audience=config.audience,
            algorithm=config.algorithm,
            required_scopes=config.required_scopes,
            base_url=config.base_url,
        )
    return JWTVerifier(
        public_key=config.public_key,
        jwks_uri=config.jwks_uri,
        issuer=config.issuer,
        audience=config.audience,
        algorithm=config.algorithm,
        required_scopes=config.required_scopes,
        base_url=config.base_url,
    )


def _build_introspection_verifier(
    config: IntrospectionAuthConfig,
) -> IntrospectionTokenVerifier:
    return IntrospectionTokenVerifier(
        introspection_url=config.introspection_url,
        client_id=config.client_id,
        client_secret=config.client_secret,
        client_auth_method=config.client_auth_method,
        required_scopes=config.required_scopes,
        cache_ttl_seconds=config.cache_ttl_seconds,
    )


def _build_oidc_proxy(config: OIDCAuthConfig, base_url: str | None) -> OIDCProxy:
    resolved_base_url = config.base_url or base_url
    if not resolved_base_url:
        raise ValueError(
            "OIDCAuthConfig requires a base_url (set it on the config or pass "
            "base_url to build_mcp_auth)."
        )
    proxy_kwargs: dict[str, Any] = {
        "config_url": config.config_url,
        "client_id": config.client_id,
        "client_secret": config.client_secret,
        "base_url": resolved_base_url,
        "audience": config.audience,
        "required_scopes": config.required_scopes,
        "enable_cimd": config.enable_cimd,
        "forward_resource": config.forward_resource,
        "require_authorization_consent": config.require_authorization_consent,
        "extra_authorize_params": config.extra_authorize_params,
    }
    if config.client_storage is not None:
        # Only override `OIDCProxy`'s default in-memory store when a durable
        # backend was supplied, so unconfigured callers keep the default.
        proxy_kwargs["client_storage"] = config.client_storage
    return (config.proxy_factory or OIDCProxy)(**proxy_kwargs)


def _multi_auth_verifiers(
    verifiers: list[TokenVerifier],
) -> Mapping[str, TokenVerifier] | list[TokenVerifier]:
    # Older MultiAuth versions take only a list. Preserve inferred IDs unless
    # they collide: FastMCP uses them to qualify the authenticated client ID.
    infer_id: Callable[[AuthProvider], str] | None = getattr(
        MultiAuth, "_configured_source_id", None
    )
    if infer_id is None:
        return verifiers
    source_ids = [infer_id(verifier) for verifier in verifiers]
    counts = Counter(source_ids)
    if len(counts) == len(verifiers):
        return verifiers

    named_verifiers: dict[str, TokenVerifier] = {}
    for source_id, verifier in zip(source_ids, verifiers, strict=True):
        if counts[source_id] > 1 and isinstance(verifier, JWTVerifier):
            allowed_client_ids = (
                sorted(verifier.allowed_client_ids)
                if isinstance(verifier, ClientAllowlistJWTVerifier)
                else None
            )
            policy = json.dumps(
                [
                    verifier.audience,
                    verifier.algorithm,
                    sorted(verifier.required_scopes),
                    allowed_client_ids,
                ],
                separators=(",", ":"),
            )
            source_id = f"{source_id}:{hashlib.sha256(policy.encode()).hexdigest()}"
        if source_id in named_verifiers:
            return verifiers
        named_verifiers[source_id] = verifier
    return named_verifiers


def _assemble_auth(
    *,
    server: AuthProvider | None,
    verifiers: list[TokenVerifier],
    base_url: str | None,
    required_scopes: list[str] | None,
) -> AuthProvider | None:
    """Combine an optional interactive server with headless verifiers.

    Returns the single provider when only one is configured, a `MultiAuth`
    when several are, or `None` when nothing is configured.
    """
    if server is not None and not verifiers:
        return server
    if server is None and len(verifiers) == 1 and not required_scopes:
        return verifiers[0]
    if verifiers:
        return MultiAuth(
            server=server,
            verifiers=_multi_auth_verifiers(verifiers),
            base_url=base_url,
            required_scopes=required_scopes,
        )
    return None


def build_mcp_auth(
    *,
    oidc: OIDCAuthConfig | None = None,
    jwt: JWTAuthConfig | Sequence[JWTAuthConfig] | None = None,
    introspection: IntrospectionAuthConfig | None = None,
    static_tokens: Mapping[str, dict[str, Any]] | None = None,
    base_url: str | None = None,
    required_scopes: list[str] | None = None,
) -> AuthProvider | None:
    """Build a FastMCP `AuthProvider` from the configured auth methods.

    Any combination may be supplied:

    - `oidc`: interactive Authorization Code + PKCE (`OIDCProxy`) for humans.
    - `jwt`: headless JWT bearer verification (`JWTVerifier`); pass a
      sequence to trust several issuers/realms, e.g. an application-token
      realm plus a user-token realm pinned via `allowed_client_ids`.
    - `introspection`: headless opaque-token verification (RFC 7662).
    - `static_tokens`: fixed tokens for local dev / CI (`StaticTokenVerifier`).

    When both an interactive server and one or more headless verifiers are
    given, they are combined with `MultiAuth` so a single server accepts both
    kinds of client. Returns `None` when nothing is configured, so callers can
    fall back to header-based credential resolution.
    """
    server = _build_oidc_proxy(oidc, base_url) if oidc is not None else None

    verifiers: list[TokenVerifier] = []
    if jwt is not None:
        jwt_configs = jwt if isinstance(jwt, Sequence) else [jwt]
        if not jwt_configs:
            raise ValueError(
                "build_mcp_auth 'jwt' sequence must not be empty; pass None to "
                "disable JWT verification."
            )
        verifiers.extend(_build_jwt_verifier(config) for config in jwt_configs)
    if introspection is not None:
        verifiers.append(_build_introspection_verifier(introspection))
    if static_tokens:
        verifiers.append(StaticTokenVerifier(dict(static_tokens)))

    return _assemble_auth(
        server=server,
        verifiers=verifiers,
        base_url=base_url,
        required_scopes=required_scopes,
    )


@dataclass(kw_only=True)
class ClientCredentials:
    """Parameters for an OAuth 2.0 client credentials grant.

    `token_url` is the issuer's token endpoint. `scope` and `audience` are sent
    when set (some issuers, e.g. Auth0, require `audience`). `auth_method`
    controls how the client authenticates: `client_secret_post` sends the
    credentials in the request body (default), `client_secret_basic` sends them
    via HTTP Basic auth.
    """

    token_url: str
    client_id: str
    client_secret: str
    scope: str | None = None
    audience: str | None = None
    auth_method: str = "client_secret_post"
    extra_params: dict[str, str] = field(default_factory=dict)


def build_client_credentials_post_kwargs(
    credentials: ClientCredentials,
) -> dict[str, Any]:
    """Return the `httpx.post` kwargs for a client credentials grant request.

    Shapes the request per `credentials.auth_method`: `client_secret_post` puts
    the credentials in the form body, `client_secret_basic` sends them via HTTP
    Basic auth. Scope, audience, and `extra_params` are added when set. Raises
    `ValueError` if `auth_method` is not one of `SUPPORTED_CLIENT_AUTH_METHODS`.
    """
    if credentials.auth_method not in SUPPORTED_CLIENT_AUTH_METHODS:
        raise ValueError(
            f"Unsupported auth_method {credentials.auth_method!r}; expected one "
            f"of {SUPPORTED_CLIENT_AUTH_METHODS}."
        )

    data: dict[str, str] = {"grant_type": "client_credentials"}
    if credentials.scope:
        data["scope"] = credentials.scope
    if credentials.audience:
        data["audience"] = credentials.audience
    data.update(credentials.extra_params)

    post_kwargs: dict[str, Any] = {"data": data}
    if credentials.auth_method == "client_secret_basic":
        post_kwargs["auth"] = httpx.BasicAuth(
            credentials.client_id, credentials.client_secret
        )
    else:
        data["client_id"] = credentials.client_id
        data["client_secret"] = credentials.client_secret
    return post_kwargs


def fetch_client_credentials_token(
    credentials: ClientCredentials,
    *,
    http_client: httpx.Client | None = None,
    timeout_seconds: int = DEFAULT_CLIENT_CREDENTIALS_TIMEOUT_SECONDS,
) -> str:
    """Perform a client credentials grant and return the access token.

    Headless clients call this to mint their own short-lived bearer token from
    stable `client_id` / `client_secret` — no browser and no refresh token
    required. The returned token is sent as `Authorization: Bearer <token>`.

    Raises `httpx.HTTPStatusError` if the token endpoint returns an error,
    `ValueError` if the response contains no `access_token`, and `ValueError`
    if `credentials.auth_method` is not one of `SUPPORTED_CLIENT_AUTH_METHODS`.
    """
    post_kwargs = build_client_credentials_post_kwargs(credentials)

    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=timeout_seconds)
    try:
        response = client.post(credentials.token_url, **post_kwargs)
        response.raise_for_status()
        payload = response.json()
    finally:
        if owns_client:
            client.close()

    if not isinstance(payload, dict):
        raise ValueError("Token endpoint response was not a JSON object.")
    access_token = payload.get("access_token")
    if not access_token or not isinstance(access_token, str):
        raise ValueError("Token endpoint response did not contain an 'access_token'.")
    return access_token
