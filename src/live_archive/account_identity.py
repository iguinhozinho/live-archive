from __future__ import annotations


def account_state_key(label: str, username: str = "") -> str:
    """Stable, non-secret key for persistent state tied to an Instagram account."""
    normalized_username = str(username or "").strip().lstrip("@").casefold()
    if normalized_username:
        return f"user:{normalized_username}"
    return f"label:{str(label or '').strip().casefold()}"


def account_state_aliases(label: str, username: str = "") -> set[str]:
    aliases = {str(label or "").strip().casefold()}
    normalized_username = str(username or "").strip().lstrip("@").casefold()
    if normalized_username:
        aliases.add(normalized_username)
        aliases.add(f"user:{normalized_username}")
    aliases.discard("")
    return aliases
