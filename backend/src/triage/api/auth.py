"""Bearer-token authentication against the Cognito user pool.

API Gateway's JWT authorizer already rejects bad tokens before the Lambda
runs. The app verifies again anyway (defense in depth): if a route is ever
reachable another way, through a misconfigured route or a local run, it must
not silently become unauthenticated. There is no bypass flag anywhere.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Any, Protocol

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from triage.config import get_settings


class SigningKeySource(Protocol):
    def get_signing_key_from_jwt(self, token: str) -> Any: ...


class CognitoVerifier:
    def __init__(
        self,
        region: str,
        user_pool_id: str,
        client_id: str,
        keys: SigningKeySource | None = None,
    ) -> None:
        self.issuer = f"https://cognito-idp.{region}.amazonaws.com/{user_pool_id}"
        self.client_id = client_id
        # Fetches Cognito's public keys once and caches them: one HTTPS call
        # per cold start, not one per request.
        self._keys = keys or jwt.PyJWKClient(f"{self.issuer}/.well-known/jwks.json")

    def verify(self, token: str) -> str:
        """Return the token owner's `sub`, or raise jwt.PyJWTError."""
        key = self._keys.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            key.key,
            # Pinned: never let the token's own header choose the algorithm.
            algorithms=["RS256"],
            issuer=self.issuer,
            options={"require": ["exp", "iat", "sub", "token_use", "client_id"]},
        )
        # Access tokens name the app client in `client_id` (ID tokens use
        # `aud`). Only access tokens are meant for calling APIs. S105 is a
        # false positive: "access" is a claim value, not a password.
        if claims["token_use"] != "access" or claims["client_id"] != self.client_id:  # noqa: S105
            raise jwt.InvalidTokenError("not an access token for this client")
        return str(claims["sub"])


@lru_cache
def get_verifier() -> CognitoVerifier:
    settings = get_settings()
    if settings.cognito_user_pool_id is None or settings.cognito_client_id is None:
        raise RuntimeError("COGNITO_USER_POOL_ID and COGNITO_CLIENT_ID must be set")
    return CognitoVerifier(
        settings.aws_region, settings.cognito_user_pool_id, settings.cognito_client_id
    )


_bearer = HTTPBearer(auto_error=False)
_UNAUTHORIZED = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="invalid or missing bearer token",
    headers={"WWW-Authenticate": "Bearer"},
)


def current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    verifier: Annotated[CognitoVerifier, Depends(get_verifier)],
) -> str:
    if credentials is None:
        raise _UNAUTHORIZED
    try:
        return verifier.verify(credentials.credentials)
    except jwt.PyJWKClientConnectionError as exc:
        # Cognito's key endpoint is unreachable: our problem, not the caller's.
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE) from exc
    except jwt.PyJWTError as exc:
        raise _UNAUTHORIZED from exc


# The user ID always comes from the verified token, never from the request.
CurrentUser = Annotated[str, Depends(current_user)]
