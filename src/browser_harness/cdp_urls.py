"""Derive URLs from a CDP URL without text joins, so its ?token= access query stays, and tell where it points."""
import ipaddress
from urllib.parse import urlsplit, urlunsplit


def cdp_path(url, path, scheme=None):
    """Return `url` with `path` after its path, the same query, no fragment, and `scheme` when given."""
    u = urlsplit(url)
    return urlunsplit((scheme or u.scheme, u.netloc, u.path.rstrip("/") + path, u.query, ""))


def is_loopback(url):
    """True when `url` points at this machine, where Chrome may hold the handshake until a person clicks Allow."""
    try:
        host = urlsplit(url).hostname or ""
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
