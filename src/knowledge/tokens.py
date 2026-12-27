"""Short-lived signed tokens that open one tenant vault.

An issuer signs with an Ed25519 private key this server never holds; the
server keeps only the public keys, up to two per issuer so one can replace
the other without a gap. A token names one vault slug in its ``vault`` claim,
is read-only and lives at most ``max_ttl_seconds``. Which vaults that slug may
resolve to is not decided here: the registry view of a tenant caller serves
discovered tenant vaults of the issuer's parent and nothing else.

The only algorithm accepted is ``EdDSA``, fixed here and never taken from the
token. Every refusal returns ``None``, so a caller learns nothing about why.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key

from knowledge import errors, principals, settings

ALGORITHM = "EdDSA"
#: Clock difference tolerated between the issuer and this server.
_LEEWAY_SECONDS = 30
_MAX_TOKEN_CHARS = 4096


def public_key(pem: str) -> Ed25519PublicKey:
    """The Ed25519 public key in ``pem``; ``E_MANIFEST_INVALID`` for anything else."""
    try:
        key: Any = load_pem_public_key(pem.replace("\\n", "\n").encode("ascii"))
    except (ValueError, TypeError, UnicodeEncodeError):
        key = None
    if not isinstance(key, Ed25519PublicKey):
        raise errors.KnowledgeConfigError(
            errors.E_MANIFEST_INVALID, "an issuer key is not an Ed25519 public key in PEM form"
        )
    return key


def resolve(token: str, issuers: Sequence[settings.IssuerSpec]) -> tuple[principals.Principal, str] | None:
    """``(principal, parent slug)`` of a valid token; ``None`` for anything else."""
    if len(token) > _MAX_TOKEN_CHARS:
        return None
    try:
        header = jwt.get_unverified_header(token)
    except Exception:  # hostile input: any failure is a refusal, never a 500
        return None
    if header.get("alg") != ALGORITHM:
        return None
    kid = header.get("kid")
    for issuer in issuers:
        for key in issuer.keys:
            if key.kid == kid and key.public_key:
                return _verified(token, issuer, key.public_key)
    return None


def _verified(
    token: str, issuer: settings.IssuerSpec, pem: str
) -> tuple[principals.Principal, str] | None:
    try:
        return _claimed(token, issuer, pem)
    except Exception:  # hostile input: any claim that breaks the arithmetic is a refusal
        return None


def _claimed(
    token: str, issuer: settings.IssuerSpec, pem: str
) -> tuple[principals.Principal, str] | None:
    try:
        claims = jwt.decode(
            token,
            public_key(pem),
            algorithms=[ALGORITHM],
            audience=issuer.audience,
            issuer=issuer.issuer,
            leeway=_LEEWAY_SECONDS,
            options={"require": ["exp", "iat", "aud", "iss"]},
        )
    except jwt.PyJWTError:
        return None
    issued, expires, slug = claims.get("iat"), claims.get("exp"), claims.get("vault")
    if not isinstance(issued, (int, float)) or not isinstance(expires, (int, float)):
        return None
    if expires - issued > issuer.max_ttl_seconds or issued > time.time() + _LEEWAY_SECONDS:
        return None
    if not isinstance(slug, str) or not settings.SLUG_PATTERN.fullmatch(slug):
        return None
    principal = principals.Principal(issuer.id, frozenset({principals.READ}), (slug,))
    return principal, issuer.tenants_of
