"""Who is at the other end of a connection to this machine's loopback: whether a request a hub got really came
through `tailscale serve`, which is what makes its Tailscale-User-Login header true. Linux only: there, every TCP
socket's owner is listed in /proc/net/tcp and /proc/net/tcp6."""
from __future__ import annotations

import os
import socket
import time

_tailscaled: list = []      # [(checked at, its uid or None)]


def _hex(ip) -> set:
    """`ip` as /proc/net/tcp* spells it: each 32-bit word of the address in the machine's byte order."""
    out = set()
    try:
        raw = socket.inet_pton(socket.AF_INET, ip)
        out.add(raw[::-1].hex().upper() if _little() else raw.hex().upper())
        raw = b"\0" * 10 + b"\xff\xff" + raw                # the same address as an IPv6 socket sees it
    except OSError:
        try:
            raw = socket.inet_pton(socket.AF_INET6, ip.split("%")[0])
        except OSError:
            return out
    words = [raw[i:i + 4] for i in range(0, 16, 4)]
    out.add("".join((w[::-1] if _little() else w).hex().upper() for w in words))
    return out


def _little() -> bool:
    import sys
    return sys.byteorder == "little"


def peer_uid(client, server) -> int | None:
    """The user that owns the socket at `client` (host, port) connected to `server` on this machine, or None when
    that cannot be told (not Linux, or the connection is gone)."""
    try:
        cport, sport = int(client[1]), int(server[1])
    except (TypeError, ValueError, IndexError):
        return None
    mine, ours = _hex(str(client[0])), _hex(str(server[0]))
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table) as f:
                rows = f.read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            cols = row.split()
            if len(cols) < 8 or cols[3] != "01":            # TCP_ESTABLISHED only: TIME_WAIT sockets report uid 0
                continue
            local, remote = cols[1].rsplit(":", 1), cols[2].rsplit(":", 1)
            if (int(local[1], 16) == cport and int(remote[1], 16) == sport
                    and local[0] in mine and remote[0] in ours):
                return int(cols[7])
    return None


def tailscaled_uid() -> int | None:
    """The user tailscaled runs as (root, as packaged), looked up at most once a minute; None if it is not running
    here or this is not Linux."""
    if _tailscaled and time.monotonic() - _tailscaled[0][0] < 60:
        return _tailscaled[0][1]
    found = []
    try:
        for pid in os.listdir("/proc"):
            if pid.isdigit():
                try:
                    with open(f"/proc/{pid}/comm") as f:
                        if f.read().strip() != "tailscaled":
                            continue
                    puid = os.stat(f"/proc/{pid}").st_uid
                    try:
                        if os.path.basename(os.readlink(f"/proc/{pid}/exe")) != "tailscaled":
                            continue
                    except OSError:             # root's /proc/<pid>/exe is unreadable by a non-root hub
                        pass
                    found.append(puid)
                except OSError:
                    continue
    except OSError:
        pass
    uid = 0 if 0 in found else (found[0] if found else None)
    _tailscaled[:] = [(time.monotonic(), uid)]
    return uid


def from_tailscale(client, server) -> bool:
    """Did this connection come from tailscaled (so its Tailscale-User-Login header is Tailscale's)? Where that
    cannot be told (not Linux), True, as before: `ham doctor` warns of it. Where it can, the connection's socket
    must belong to tailscaled's user (root's when tailscaled is not found). A tailscaled run as this same user
    cannot be told apart from this user's other programs: told_apart() says so."""
    uid = peer_uid(client, server)
    if uid is None:
        return not os.path.exists("/proc/net/tcp")
    ts = tailscaled_uid()
    return uid == (ts if ts is not None else 0)


def told_apart() -> bool:
    """Can a hub here tell Tailscale's connections from those of other programs of this user? Not when this is not
    Linux, or when tailscaled runs as this same (non-root) user."""
    if not os.path.exists("/proc/net/tcp"):
        return False
    ts = tailscaled_uid()
    return ts is None or ts != os.getuid() or ts == 0
