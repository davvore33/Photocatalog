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
    """The key for this endpoint: the one stored for it in the keyring, else the environment variable,
    else None. (What was stored for an address beats an ambient variable, which may be meant for
    another service.) A missing keyring is not an error here: servers on your own machine need no key."""
    try:
        stored = _keyring().get_password(SERVICE, account)
    except Exception:  # no keyring, or the backend failed: fall through to the environment
        stored = None
    return stored or os.environ.get(KEY_ENV) or None


def where(account: str) -> str:
    """Where the key for this endpoint comes from, for `provider status` (never the key itself)."""
    try:
        stored = _keyring().get_password(SERVICE, account)
    except KeyStoreUnavailable as exc:
        stored, note = None, f" ({exc})"
    except Exception as exc:
        stored, note = None, f" (the keyring failed: {exc})"
    else:
        note = ""
    if stored:
        return "the system keyring"
    if os.environ.get(KEY_ENV):
        return f"the {KEY_ENV} environment variable (it is sent to this address)"
    return "none" + note


def set_key(account: str, key: str) -> None:
    keyring = _keyring()
    try:
        keyring.set_password(SERVICE, account, key)
    except Exception as exc:
        raise _wrap(exc) from exc


def delete(account: str) -> None:
    """Remove the stored key. A missing entry is fine; a keyring that fails is reported."""
    try:
        keyring = _keyring()
    except KeyStoreUnavailable:  # no keyring: nothing can have been stored in one
        return
    from keyring.errors import PasswordDeleteError

    try:
        keyring.delete_password(SERVICE, account)
    except PasswordDeleteError:  # nothing stored for this address
        return
    except Exception as exc:
        raise _wrap(exc) from exc
