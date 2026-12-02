"""
Authentication utilities for password hashing and JWT tokens
"""

import bcrypt
from jose import JWTError, jwt
from datetime import timedelta, datetime, timezone
import os
from typing import Optional

# Configuration
_ENVIRONMENT = os.getenv("ENVIRONMENT", os.getenv("APP_ENV", "")).strip().lower()
_IS_PRODUCTION = _ENVIRONMENT in {"production", "prod", "staging"}

# The ONLY environments where running without an explicit SECRET_KEY is
# allowed.  Anything else — production, staging, or an unset/unknown
# ENVIRONMENT — must fail at startup instead of silently signing JWTs
# with a guessable key.
_INSECURE_ENVIRONMENTS = frozenset({"development", "test"})
_DEV_FALLBACK_KEY = "dev-only-insecure-secret-key-change-me"


def resolve_secret_key(raw_key: Optional[str], environment: str) -> str:
    """Return the JWT signing key, refusing unsafe startup configurations.

    ``SECRET_KEY`` is required unless ``environment`` is *explicitly*
    ``development`` or ``test`` (case-insensitive, surrounding whitespace
    ignored).  An unset ENVIRONMENT therefore fails loudly rather than
    falling back to the development key.
    """
    if raw_key:
        return raw_key
    if environment.strip().lower() not in _INSECURE_ENVIRONMENTS:
        raise RuntimeError(
            "SECRET_KEY is required when ENVIRONMENT is "
            f"'{environment.strip() or '<unset>'}' — the insecure development "
            "fallback is only allowed when ENVIRONMENT is explicitly "
            "'development' or 'test'. Set SECRET_KEY (recommended), or set "
            "ENVIRONMENT=development for local development only."
        )
    return _DEV_FALLBACK_KEY


SECRET_KEY = resolve_secret_key(os.getenv("SECRET_KEY"), _ENVIRONMENT)
if not os.getenv("SECRET_KEY"):
    # Development/test only.  The fallback value is a well-known constant
    # shipped in source (never a real secret); it is never used when a
    # SECRET_KEY is configured.
    print(
        "WARNING: SECRET_KEY is not set. Using a development-only fallback. "
        "Set SECRET_KEY before deploying."
    )

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "30"))


def hash_password(password: str) -> str:
    """Hash a password using bcrypt"""
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(password.encode(), salt).decode()


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a plain password against a hash"""
    return bcrypt.checkpw(plain_password.encode(), hashed_password.encode())


def create_access_token(data: dict, expires_delta: timedelta = None) -> str:
    """Create a JWT access token"""
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)

    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt


def decode_access_token(token: str) -> dict:
    """Decode and verify a JWT token"""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return payload
    except JWTError:
        return None
