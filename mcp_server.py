"""Optional OAuth-protected MCP resource server; no authorization server is embedded."""

import os
import re
from mcp.server.auth.middleware.auth_context import get_access_token
from youtube_transcript_api import (AgeRestricted, NoTranscriptFound, RequestBlocked, TranscriptsDisabled,
                                    VideoUnavailable, VideoUnplayable, YouTubeRequestFailed)
from requests.exceptions import RequestException
from dataclasses import dataclass
from urllib.parse import urlsplit
from typing import Any

import jwt
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl
from starlette.concurrency import run_in_threadpool

SCOPE = "transcripts:read"


def https_url(value: str, name: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment):
        raise ValueError(f"{name} must be an absolute HTTPS URL without credentials, query or fragment")
    return value


@dataclass(frozen=True)
class OAuthConfig:
    issuer: str
    jwks_url: str
    resource: str
    subjects: frozenset[str]

    @classmethod
    def from_env(cls):
        issuer = https_url(os.environ.get("MCP_OAUTH_ISSUER", ""), "MCP_OAUTH_ISSUER")
        jwks = https_url(os.environ.get("MCP_OAUTH_JWKS_URL", ""), "MCP_OAUTH_JWKS_URL")
        resource = https_url(os.environ.get("MCP_RESOURCE_URL", ""), "MCP_RESOURCE_URL")
        if urlsplit(resource).path != "/mcp":
            raise ValueError("MCP_RESOURCE_URL must end in /mcp (no trailing slash)")
        subjects = frozenset(s.strip() for s in os.environ.get("MCP_ALLOWED_SUBJECTS", "").split(",") if s.strip())
        if not subjects:
            raise ValueError("MCP_ALLOWED_SUBJECTS must explicitly allow at least one OAuth subject")
        return cls(issuer, jwks, resource, subjects)


class OAuthTokenVerifier:
    def __init__(self, config: OAuthConfig):
        self.config = config
        # Only this administrator-configured URL is used; never a token's jku/x5u.
        self.jwks = jwt.PyJWKClient(config.jwks_url, cache_jwk_set=True, lifespan=300, timeout=5)

    def _verify(self, token: str) -> AccessToken | None:
        try:
            signing_key = self.jwks.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token, signing_key.key, algorithms=["RS256"],
                issuer=self.config.issuer, audience=self.config.resource,
                options={"require": ["exp", "iat", "sub", "iss", "aud"]},
            )
            if claims["sub"] not in self.config.subjects:
                return None
            scope = claims.get("scope", "")
            if not isinstance(scope, str):
                return None
            return AccessToken(
                token=token, client_id=str(claims.get("azp", claims["sub"])),
                subject=claims["sub"], scopes=scope.split(),
                expires_at=int(claims["exp"]), resource=self.config.resource,
            )
        except (jwt.PyJWTError, ValueError, TypeError, KeyError):
            # Never return token contents, provider errors or configuration to clients.
            return None

    async def verify_token(self, token: str) -> AccessToken | None:
        return await run_in_threadpool(self._verify, token)


def build_mcp(config, fetch_track, extract_video_id, snapshots):
    def owner():
        token = get_access_token()
        if not token or not token.subject:
            raise ToolError("authentication_required")
        return token.subject

    public_url = urlsplit(config.resource)
    origin = f"{public_url.scheme}://{public_url.netloc}"
    mcp = FastMCP(
        "YouTube Transcribe", stateless_http=True, json_response=True,
        streamable_http_path="/mcp", max_request_body_size=65536,
        token_verifier=OAuthTokenVerifier(config),
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(config.issuer), resource_server_url=AnyHttpUrl(config.resource),
            required_scopes=[SCOPE], validate_token_resource=True,
        ),
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[public_url.netloc], allowed_origins=[origin],
        ),
    )
    annotations = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
    metadata = {"securitySchemes": [{"type": "oauth2", "scopes": [SCOPE]}]}

    @mcp.tool(annotations=annotations, meta=metadata)
    async def get_transcript(video: str, languages: list[str] | None = None) -> dict[str, Any]:
        """Fetch all available captions by YouTube URL or ID and return the first numbered page."""
        video_id = video if re.fullmatch(r"[A-Za-z0-9_-]{11}", video) else extract_video_id(video)
        if not video_id:
            raise ToolError("invalid_input")
        subject = owner()
        try:
            track = await run_in_threadpool(fetch_track, video_id, languages)
        except RequestBlocked:
            raise ToolError("upstream_blocked") from None
        except (VideoUnavailable, VideoUnplayable, AgeRestricted):
            raise ToolError("video_unavailable") from None
        except (TranscriptsDisabled, NoTranscriptFound):
            raise ToolError("captions_unavailable") from None
        except (RequestException, YouTubeRequestFailed) as exc:
            cause = exc if getattr(exc, "response", None) is not None else (exc.__cause__ or exc.__context__ or exc)
            status = getattr(getattr(cause, 'response', None), "status_code", None)
            code = {403: "upstream_blocked", 429: "rate_limited"}.get(status, "upstream_unavailable")
            raise ToolError(code) from None
        except Exception:
            raise ToolError("upstream_unavailable") from None
        try:
            return await run_in_threadpool(snapshots.save, subject, video_id, track)
        except ValueError:
            raise ToolError("captions_unavailable") from None

    @mcp.tool(annotations=annotations, meta=metadata)
    async def read_transcript(transcript_id: str, cursor: str | None = None) -> dict[str, Any]:
        """Read a saved transcript. Omit cursor to restart; null next_cursor marks the end."""
        try:
            return await run_in_threadpool(snapshots.read, owner(), transcript_id, cursor)
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    return mcp
