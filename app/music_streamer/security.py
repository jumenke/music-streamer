"""Login (HTTP Basic), DNS rebinding protection and signed audio links for the speakers."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import socket
import time
from urllib.parse import urlsplit

# Names under which this machine is typically reachable on a LAN (in addition to IP addresses)
LOCAL_SUFFIXES = ("", ".local", ".lan", ".home", ".home.arpa", ".fritz.box", ".localdomain", ".internal")
MAX_FAILS = 10       # failed logins per IP …
FAIL_WINDOW = 600    # … within this many seconds; the IP is then blocked for as long


def host_name(header: str | None) -> str:
    """Host header -> name or IP without the port, lower case."""
    host = (header or "").strip().lower()
    if host.startswith("["):                      # [IPv6]:port
        return host[1:host.find("]")] if "]" in host else host
    name, sep, port = host.rpartition(":")
    if sep and port.isdigit() and ":" not in name:
        host = name
    return host.rstrip(".")


def is_ip(name: str) -> bool:
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def allowed_host_names(extra: list[str], public_url: str | None) -> set[str] | None:
    """Host names under which the web interface may be used. None = no check."""
    names = [host_name(h).replace("*.", ".", 1) for h in extra]
    if "*" in names:
        return None
    allowed = {"localhost"} | {n for n in names if n}
    if public_url:
        allowed.add(host_name(urlsplit(public_url).netloc))
    full = socket.gethostname().lower().rstrip(".")
    for base in {full, full.split(".")[0]}:
        if base:
            allowed.update(base + suffix for suffix in LOCAL_SUFFIXES)
    return allowed


def host_allowed(header: str | None, allowed: set[str] | None) -> bool:
    if allowed is None:
        return True
    host = host_name(header)
    if not host or is_ip(host):
        return True
    return any(host == name or (name.startswith(".") and host.endswith(name)) for name in allowed)


class Auth:
    """One user with a password; blocks IPs after too many failed attempts."""

    def __init__(self, spec: str):
        user, _, password = spec.partition(":")
        self.user, self.password = user.encode("utf-8"), password.encode("utf-8")
        # Key for audio links: speakers cannot log in, so they get signed links instead.
        # It depends only on the credentials, so links survive a restart.
        self._media_key = hashlib.sha256(b"music-streamer media\0" + self.user + b":" + self.password).digest()
        self._fails: dict[str, list[float]] = {}

    def check(self, header: str | None) -> bool | None:
        """True: valid, False: wrong, None: no credentials sent."""
        scheme, _, value = (header or "").partition(" ")
        if scheme.lower() != "basic" or not value.strip():
            return None
        try:
            user, sep, password = base64.b64decode(value.strip(), validate=True).partition(b":")
        except (binascii.Error, ValueError):
            return False
        ok_user = hmac.compare_digest(user, self.user)
        ok_password = hmac.compare_digest(password, self.password)
        return bool(sep) and ok_user and ok_password

    def blocked(self, ip: str) -> bool:
        record = self._fails.get(ip)
        if record and time.monotonic() - record[1] > FAIL_WINDOW:
            del self._fails[ip]
            return False
        return bool(record) and record[0] >= MAX_FAILS

    def failed(self, ip: str) -> None:
        now = time.monotonic()
        if len(self._fails) > 10000:
            self._fails = {k: v for k, v in self._fails.items() if now - v[1] <= FAIL_WINDOW}
        record = self._fails.setdefault(ip, [0, now])
        record[0] += 1

    def succeeded(self, ip: str) -> None:
        self._fails.pop(ip, None)

    def media_token(self, name: str) -> str:
        return hmac.new(self._media_key, name.encode("utf-8"), hashlib.sha256).hexdigest()[:32]

    def media_token_ok(self, name: str, token: str | None) -> bool:
        return hmac.compare_digest(self.media_token(name), token or "")
