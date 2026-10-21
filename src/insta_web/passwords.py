"""Email + password sign-in (alongside Google). Invite-only like Google: an admin creates a
temporary password for a user, shown once; the user must replace it at first sign-in.

Storage: scrypt (stdlib hashlib) with a random 16-byte salt per password, stored as
"scrypt$n$r$p$salt$hash". Passwords and temporary passwords are never stored, logged,
audited or put in the session cookie.
"""
import base64
import hashlib
import hmac
import secrets
from datetime import timedelta

N, R, P, DKLEN = 2 ** 14, 8, 1, 32      # ~16 MiB per hash: fine on a 1 GB server, slow for attackers
MIN_LENGTH = 10
LOCK_AFTER = 5                          # failed attempts in a row ...
LOCK_FOR = timedelta(minutes=15)        # ... lock the account for this long
TEMP_VALID_FOR = timedelta(days=7)      # a temporary password must be replaced within a week
_ALPHABET = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789"   # no 0/O, 1/l/I
_COMMON = {"password", "password1", "password123", "1234567890", "12345678910", "qwertyuiop", "iloveyou",
           "welcome123", "admin12345", "letmein123", "instagram1", "instagram123"}


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=N, r=R, p=P, dklen=DKLEN, maxmem=64 * 1024 * 1024)
    return f"scrypt${N}${R}${P}${_b64(salt)}${_b64(h)}"


def verify_password(password: str, stored: str | None) -> bool:
    """Constant-time check; False for anything malformed (never raises)."""
    try:
        algo, n, r, p, salt, h = (stored or "").split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=_unb64(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(_unb64(h)), maxmem=64 * 1024 * 1024)
        return hmac.compare_digest(got, _unb64(h))
    except (ValueError, TypeError):
        return False


# A hash of a random value, used to spend the same time when the email is unknown (no timing hint).
_DUMMY = hash_password(secrets.token_urlsafe(16))


def burn_time(password: str) -> None:
    verify_password(password, _DUMMY)


def temporary_password() -> str:
    """Easy to read out or type: three groups of four, e.g. 'Kx7p-M2qa-T9wz'."""
    return "-".join("".join(secrets.choice(_ALPHABET) for _ in range(4)) for _ in range(3))


def password_problems(password: str, email: str = "") -> list[str]:
    out = []
    if len(password) < MIN_LENGTH:
        out.append(f"Use at least {MIN_LENGTH} characters.")
    if password.lower() in _COMMON or len(set(password)) < 4:
        out.append("This password is too easy to guess.")
    local = email.split("@")[0].lower()
    if len(local) >= 4 and local in password.lower():
        out.append("Don't use your email name in the password.")
    return out
