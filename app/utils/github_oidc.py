import asyncio
from typing import Any

import jwt
import structlog

logger = structlog.get_logger(__name__)

ISSUER = "https://token.actions.githubusercontent.com"

_jwks_client = jwt.PyJWKClient(f"{ISSUER}/.well-known/jwks", timeout=10)


async def is_token_for_run(
    token: str, audience: str, provider_data: dict[str, Any]
) -> bool:
    run_id = provider_data.get("run_id")
    if not run_id:
        return False

    try:
        signing_key = await asyncio.to_thread(
            _jwks_client.get_signing_key_from_jwt, token
        )
        claims = jwt.decode(
            token,
            signing_key,
            algorithms=["RS256"],
            audience=audience,
            issuer=ISSUER,
            options={"require": ["exp", "iat", "aud", "iss"]},
        )
    except jwt.PyJWTError as error:
        logger.warning(
            "GitHub OIDC token rejected", audience=audience, error=str(error)
        )
        return False

    repository = f"{provider_data.get('owner')}/{provider_data.get('repo')}"
    if claims.get("repository") != repository or claims.get("run_id") != run_id:
        logger.warning(
            "GitHub OIDC token is for another run",
            audience=audience,
            repository=claims.get("repository"),
            run_id=claims.get("run_id"),
        )
        return False
    return True
