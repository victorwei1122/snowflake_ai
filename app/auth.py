from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jwt
from cryptography.hazmat.primitives import serialization


def _read_private_key(
    private_key_path: Path,
    passphrase: str | None,
):
    # Snowflake accepts PEM-formatted RSA keys for registration, while the Python
    # connector prefers DER/PKCS8 bytes. This helper loads the key once so both
    # auth paths can reuse the same source file.
    password = passphrase.encode("utf-8") if passphrase else None
    return serialization.load_pem_private_key(
        private_key_path.read_bytes(),
        password=password,
    )


def connector_private_key_bytes(
    private_key_path: Path,
    passphrase: str | None,
) -> bytes:
    private_key = _read_private_key(private_key_path, passphrase)
    return private_key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def public_key_fingerprint(
    private_key_path: Path,
    passphrase: str | None,
) -> str:
    private_key = _read_private_key(private_key_path, passphrase)
    public_key = private_key.public_key()
    public_key_der = public_key.public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    digest = hashlib.sha256(public_key_der).digest()
    return "SHA256:" + base64.b64encode(digest).decode("utf-8")


def normalize_account_identifier(account_identifier: str) -> str:
    value = account_identifier.strip()
    if ".global" not in value and "." in value:
        value = value.split(".", 1)[0]
    return value.replace(".", "-").upper()


def create_keypair_jwt(
    *,
    account_identifier: str,
    user: str,
    private_key_path: Path,
    passphrase: str | None,
    lifetime_minutes: int = 59,
) -> str:
    # REST APIs expect the account identifier and username in Snowflake's
    # normalized uppercase form, plus the registered public-key fingerprint.
    private_key = _read_private_key(private_key_path, passphrase)
    normalized_account = normalize_account_identifier(account_identifier)
    normalized_user = user.upper()
    qualified_user = f"{normalized_account}.{normalized_user}"
    fingerprint = public_key_fingerprint(private_key_path, passphrase)
    now = datetime.now(UTC)
    payload = {
        "iss": f"{qualified_user}.{fingerprint}",
        "sub": qualified_user,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=lifetime_minutes)).timestamp()),
    }
    return jwt.encode(payload, private_key, algorithm="RS256")
