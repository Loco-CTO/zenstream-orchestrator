import hashlib

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

password_hasher = PasswordHasher()


def verify_password(stored: str, scheme: str, password: str) -> bool:
    if (
        not isinstance(stored, str)
        or not stored.isascii()
        or not stored.startswith("$argon2id$")
    ):
        return False

    if scheme == "argon2id-sha256":
        # Only migrated credentials use SHA-256 as an input to Argon2id.
        # The SHA-256 digest alone is never used for verification.
        # codeql[py/weak-sensitive-data-hashing]
        password = hashlib.sha256(password.encode("utf-8")).hexdigest()
    elif scheme != "argon2id":
        return False

    try:
        return password_hasher.verify(stored, password)
    except (InvalidHashError, VerificationError):
        return False
