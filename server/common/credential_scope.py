"""Saved credentials may only be reused for the same service endpoint."""

from urllib.parse import urlsplit


def same_credential_scope(first: str, second: str) -> bool:
    def scope(value: str) -> tuple:
        url = urlsplit(value.strip())
        scheme = url.scheme.lower()
        port = url.port if url.port is not None else (443 if scheme == "https" else 80)
        return (
            scheme,
            (url.hostname or "").lower(),
            port,
            url.path.rstrip("/"),
            url.query,
        )

    try:
        return scope(first) == scope(second)
    except ValueError:
        return False
