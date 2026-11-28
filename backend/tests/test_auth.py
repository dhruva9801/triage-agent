from __future__ import annotations

import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from triage.api.app import app
from triage.api.auth import CognitoVerifier, get_verifier

REGION, POOL, CLIENT = "us-east-1", "us-east-1_TEST", "test-client"
ISSUER = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}"
SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@dataclass
class _Key:
    key: Any


class FakeKeys:
    """Stands in for Cognito's JWKS endpoint: always returns our public key."""

    def get_signing_key_from_jwt(self, token: str) -> _Key:
        return _Key(SIGNING_KEY.public_key())


def make_token(signer: rsa.RSAPrivateKey = SIGNING_KEY, **overrides: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": "user-123",
        "iss": ISSUER,
        "client_id": CLIENT,
        "token_use": "access",
        "iat": now,
        "exp": now + 300,
        **overrides,
    }
    return jwt.encode(claims, signer, algorithm="RS256")


@pytest.fixture
def client() -> Iterator[TestClient]:
    app.dependency_overrides[get_verifier] = lambda: CognitoVerifier(
        REGION, POOL, CLIENT, keys=FakeKeys()
    )
    yield TestClient(app)
    app.dependency_overrides.clear()


def _get_me(client: TestClient, token: str | None) -> int:
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    return client.get("/me", headers=headers).status_code


def test_valid_access_token_returns_the_callers_sub(client: TestClient) -> None:
    response = client.get("/me", headers={"Authorization": f"Bearer {make_token()}"})

    assert response.status_code == 200
    assert response.json() == {"sub": "user-123"}


def test_health_needs_no_token(client: TestClient) -> None:
    assert client.get("/health").status_code == 200


@pytest.mark.parametrize(
    "token",
    [
        None,
        "not-a-jwt",
        make_token(exp=int(time.time()) - 60),
        make_token(iss="https://cognito-idp.us-east-1.amazonaws.com/someone-elses-pool"),
        make_token(client_id="another-app"),
        make_token(token_use="id"),  # noqa: S106 - a claim value, not a password
        make_token(signer=OTHER_KEY),
    ],
    ids=["missing", "garbage", "expired", "wrong-issuer", "wrong-client", "id-token", "forged"],
)
def test_bad_tokens_are_rejected(client: TestClient, token: str | None) -> None:
    assert _get_me(client, token) == 401
