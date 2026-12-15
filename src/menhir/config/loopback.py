"""Loopback policy shared by the server and standalone scanner."""

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_loopback_host(host: str) -> bool:
    """Return True if *host* is a known loopback address."""
    return host.strip().lower() in _LOOPBACK_HOSTS
