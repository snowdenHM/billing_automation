"""Encryption for the few values that must not sit readable in the database.

Used for vendors' and customers' bank and contact details: a leaked
database dump or a query run by the wrong person should not give up
account numbers.

``FIELD_ENCRYPTION_KEY`` holds one or more secrets, comma separated. The
first encrypts; all of them decrypt, so a key is rotated by putting the
new one in front. The key derived from ``SECRET_KEY`` is always tried
last: it is what encrypts when nothing is configured, and values written
then must stay readable after a dedicated key is added.
"""

import base64
import hashlib
import json

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings


class DecryptionError(Exception):
    """The stored value cannot be read with any configured key."""


def _fernet():
    configured = getattr(settings, "FIELD_ENCRYPTION_KEY", "") or ""
    secrets = [s.strip() for s in configured.split(",") if s.strip()]
    secrets.append(settings.SECRET_KEY)
    return MultiFernet([
        Fernet(base64.urlsafe_b64encode(
            hashlib.sha256(b"billmunshi.field-crypto:" + s.encode()).digest()
        ))
        for s in secrets
    ])


def encrypt_json(value) -> str:
    return _fernet().encrypt(json.dumps(value).encode()).decode()


def decrypt_json(token):
    try:
        return json.loads(_fernet().decrypt(token.encode()))
    except InvalidToken as exc:
        raise DecryptionError("Stored value cannot be decrypted.") from exc
