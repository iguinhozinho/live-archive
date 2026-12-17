"""Preflight only server-resolved CDN manifests. Reject redirects rather than following them."""
import ipaddress
import re
import socket
from urllib.parse import urlsplit

import requests


def checked_manifest(url):
    try:
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.fragment or not re.fullmatch(
                r"(?:[a-z0-9-]+\.)+(?:cdninstagram\.com|fbcdn\.net)(?::443)?", parts.netloc)
                or not parts.path.lower().endswith((".mpd", ".m3u8"))
                or any(ord(c) <= 32 or c == "\\" for c in url)):
            return None
        addresses = socket.getaddrinfo(parts.hostname, 443, type=socket.SOCK_STREAM)
        for addr in addresses:
            ip = ipaddress.ip_address(addr[4][0])
            if not ip.is_global or ip.is_multicast:
                return None
        if not addresses:
            return None
        with requests.Session() as session:
            session.trust_env = False
            with session.get(url, stream=True, allow_redirects=False, timeout=6) as response:
                return url if response.status_code == 200 else None
    except (ValueError, OSError, requests.RequestException):
        return None
