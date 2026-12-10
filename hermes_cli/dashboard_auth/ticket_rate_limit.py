"""Per-peer budget for socket-ticket mints: ``POST /api/auth/ws-ticket`` (``routes``) and
``POST /api/webapp/socket-ticket`` (``web_routers.webapp``) draw from one sliding window per
client IP, process-local, like the password-login throttle.

A phone in a reconnect loop once minted ~5,000 tickets a minute (each a request plus an audit line)
and helped run the dashboard out of file descriptors (hermes-agent-m82.13). A normal reconnect needs
a handful. Loopback (or no IP) gets more room: a local reverse proxy puts every client there. The
two routes share the budget so a peer cannot double its rate by alternating between them."""
from __future__ import annotations

import ipaddress
import math
import threading
import time
from collections import OrderedDict, deque

RATE_MAX = 20
RATE_MAX_LOCAL = 200
RATE_WINDOW_SEC = 10.0
_MAX_BUCKETS = 4096
_mints: OrderedDict[str, deque[float]] = OrderedDict()
_lock = threading.Lock()


def is_local_ip(ip: str) -> bool:
    if not ip:
        return True
    try:
        return ipaddress.ip_address(ip.split("%", 1)[0]).is_loopback
    except ValueError:
        return True  # "testclient" and other non-IP peers are in-process


def retry_after(ip: str) -> int:
    """0 if ``ip`` may mint a ticket now (recorded), else whole seconds until it may."""
    now = time.monotonic()
    cutoff = now - RATE_WINDOW_SEC
    limit = RATE_MAX_LOCAL if is_local_ip(ip) else RATE_MAX
    with _lock:
        key = ip or "_unknown_"
        bucket = _mints.get(key)
        if bucket is None:
            if len(_mints) >= _MAX_BUCKETS:
                for k in [k for k, b in _mints.items() if not b or b[-1] < cutoff]:
                    del _mints[k]
            while len(_mints) >= _MAX_BUCKETS:
                _mints.popitem(last=False)
            bucket = _mints[key] = deque()
        else:
            _mints.move_to_end(key)
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            return max(1, math.ceil(bucket[0] - cutoff))
        bucket.append(now)
        return 0


def reset() -> None:
    """Test-only: clear all buckets."""
    with _lock:
        _mints.clear()
