"""Versioned, conservative identity for the exact CDP WebSocket URL."""
import hashlib
import json
import re
from urllib.parse import urlsplit


def browser_identity(url):
    try:
        if not isinstance(url, str) or not url or any(ord(c) <= 32 or ord(c) >= 127 for c in url) or "#" in url or "\\" in url:
            return None
        u = urlsplit(url)
        if u.scheme not in ("ws", "wss") or not u.hostname or not re.fullmatch(r"/devtools/browser/[A-Za-z0-9_-]+", u.path):
            return None
        host = u.hostname.lower()
        port = u.port if u.port is not None else (443 if u.scheme == "wss" else 80)
        if not 1 <= port <= 65535 or u.netloc.endswith(":"):
            return None
        # Preserve raw userinfo and query bytes: credentials must match exactly.
        userinfo = u.netloc.rpartition("@")[0] if "@" in u.netloc else None
        parts = [u.scheme, host, port, u.path, userinfo, u.query, "?" in url]
        data = json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode()
        return "sha256-v1:" + hashlib.sha256(data).hexdigest()
    except (ValueError, UnicodeError):
        return None
