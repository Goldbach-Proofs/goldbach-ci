"""Stateless JWT issuing and verification for CI Workers (zero DB lookup in v1)."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime

import jwt

from ..shared.project_build import BACKGROUND_TIER
from ..shared.protocol import IssueTokenResponse, TrustLevel, WorkerJwtClaims

JWT_ALGORITHM = "HS256"


class JwtAuthError(ValueError):
    """Raised when a worker JWT is missing, malformed, expired, or invalid."""


def issue_worker_jwt(
    *,
    secret: str,
    worker_id: str,
    tier: str,
    trust: TrustLevel = TrustLevel.TRUSTED,
    days: int = 180,
    master_url: str = "http://127.0.0.1:8780",
) -> IssueTokenResponse:
    now = int(time.time())
    exp = now + days * 86400
    jti = uuid.uuid4().hex
    claims = WorkerJwtClaims(
        sub=worker_id,
        trust=trust,
        tier=tier,
        jti=jti,
        iat=now,
        exp=exp,
    )
    token = jwt.encode(claims.model_dump(mode="json"), secret, algorithm=JWT_ALGORITHM)
    env_snippet = f"CI_MASTER_URL={master_url.rstrip('/')}\nCI_WORKER_JWT={token}\n"
    if trust == TrustLevel.TRUSTED and tier != BACKGROUND_TIER:
        env_snippet += "GOLDBACH_LECK_OBSERVATION=1\n"
    return IssueTokenResponse(
        worker_id=worker_id,
        tier=tier,
        trust=trust,
        jti=jti,
        expires_at=datetime.fromtimestamp(exp, tz=UTC),
        jwt=token,
        env_snippet=env_snippet,
    )


def verify_worker_jwt(token: str, secret: str) -> WorkerJwtClaims:
    if not token:
        raise JwtAuthError("missing bearer token")
    try:
        payload = jwt.decode(
            token, secret, algorithms=[JWT_ALGORITHM], options={"require": ["sub", "exp", "iat", "jti"]}
        )
        claims = WorkerJwtClaims.model_validate(payload)
    except jwt.ExpiredSignatureError as exc:
        raise JwtAuthError("worker token expired") from exc
    except (jwt.InvalidTokenError, ValueError) as exc:
        raise JwtAuthError(f"invalid worker token: {exc}") from exc
    if claims.trust != TrustLevel.TRUSTED:
        raise JwtAuthError("untrusted workers are not enabled in CI v4")
    return claims
