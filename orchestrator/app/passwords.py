import hashlib

from argon2 import PasswordHasher, Type, extract_parameters
from argon2.exceptions import InvalidHashError, VerificationError

password_hasher = PasswordHasher()


def password_hash_is_supported(stored: str, scheme: str) -> bool:
    if (
        scheme not in {"argon2id", "argon2id-sha256"}
        or not isinstance(stored, str)
        or not stored.isascii()
        or not stored.startswith("$argon2id$")
    ):
        return False
    try:
        parameters = extract_parameters(stored)
    except (InvalidHashError, ValueError):
        return False
    return (
        parameters.type is Type.ID
        and parameters.version in {16, 19}
        and parameters.parallelism >= 1
        and parameters.time_cost >= 1
        and parameters.memory_cost >= 8 * parameters.parallelism
        and parameters.salt_len >= 8
        and parameters.hash_len >= 4
    )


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
