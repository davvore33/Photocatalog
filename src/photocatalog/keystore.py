"""API keys, kept in the operating system's keyring and nowhere else (FR-23).

Never in the profile, never in a log. Where no keyring exists (some headless Linux setups) storing a
key is refused rather than falling back to a plain file; the environment variable below is the
alternative there, and for scripts: it lives in the process, not on disk.
"""
import os

SERVICE = "photocatalog"
KEY_ENV = "PHOTOCATALOG_API_KEY"


class KeyStoreUnavailable(RuntimeError):
    pass


def _keyring():
    try:
        import keyring
        from keyring.backends import fail, null
    except ImportError as exc:  # pragma: no cover - keyring is a dependency
        raise KeyStoreUnavailable("the 'keyring' package is not installed") from exc
    if isinstance(keyring.get_keyring(), (fail.Keyring, null.Keyring)):
        raise KeyStoreUnavailable(
            f"this system has no keyring to keep an API key in; set {KEY_ENV} in the environment instead"
        )
    return keyring


def _wrap(exc: Exception) -> KeyStoreUnavailable:
    return KeyStoreUnavailable(f"the system keyring refused: {exc}")


def get(account: str) -> str | None:
    """The key for this endpoint: the environment variable if set, else the keyring, else None.
    A missing keyring is not an error here: servers on your own machine need no key."""
    env = os.environ.get(KEY_ENV)
    if env:
        return env
    try:
        return _keyring().get_password(SERVICE, account)
    except KeyStoreUnavailable:
        return None
    except Exception:  # keyring.errors.KeyringError and backend-specific failures
        return None


def where(account: str) -> str:
    """Where the key for this endpoint comes from, for `provider status` (never the key itself)."""
    if os.environ.get(KEY_ENV):
        return f"the {KEY_ENV} environment variable"
    try:
        stored = _keyring().get_password(SERVICE, account)
    except KeyStoreUnavailable as exc:
        return f"none ({exc})"
    except Exception as exc:
        return f"unknown ({exc})"
    return "the system keyring" if stored else "none"


def set_key(account: str, key: str) -> None:
    keyring = _keyring()
    try:
        keyring.set_password(SERVICE, account, key)
    except Exception as exc:
        raise _wrap(exc) from exc


def delete(account: str) -> None:
    try:
        keyring = _keyring()
        keyring.delete_password(SERVICE, account)
    except KeyStoreUnavailable:
        return
    except Exception:  # no such entry
        return
