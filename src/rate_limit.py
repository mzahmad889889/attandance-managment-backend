"""Slow down password guessing on the login form.

Counts failed logins per email and per client address in memory. Gunicorn runs one
worker process by default (WEB_CONCURRENCY), so the counts are shared by every request;
with more processes each keeps its own count, which still caps guessing per process.
"""
import os
import threading
import time
from collections import deque

WINDOW_SECONDS = int(os.environ.get('LOGIN_WINDOW_SECONDS', '900'))       # 15 minutes
MAX_FAILURES_PER_EMAIL = int(os.environ.get('LOGIN_MAX_FAILURES_EMAIL', '10'))
MAX_FAILURES_PER_IP = int(os.environ.get('LOGIN_MAX_FAILURES_IP', '30'))
_MAX_KEYS = 10000


class FailureLimiter:
    def __init__(self, window_seconds=WINDOW_SECONDS):
        self.window = window_seconds
        self._failures = {}
        self._lock = threading.Lock()

    def _recent(self, key, now):
        q = self._failures.get(key)
        if q is None:
            return None
        while q and now - q[0] > self.window:
            q.popleft()
        if not q:
            del self._failures[key]
            return None
        return q

    def retry_after(self, key, limit):
        """Seconds until `key` may try again, or 0 if it is under `limit`."""
        now = time.monotonic()
        with self._lock:
            q = self._recent(key, now)
            if q is None or len(q) < limit:
                return 0
            return max(1, int(self.window - (now - q[0])) + 1)

    def record_failure(self, key):
        now = time.monotonic()
        with self._lock:
            if len(self._failures) >= _MAX_KEYS:
                for k in list(self._failures):
                    self._recent(k, now)
                if len(self._failures) >= _MAX_KEYS:
                    self._failures.clear()
            self._failures.setdefault(key, deque()).append(now)

    def reset(self, key):
        with self._lock:
            self._failures.pop(key, None)


login_limiter = FailureLimiter()


def client_ip(request):
    """Address of the caller as seen by the reverse proxy in front of the API.

    Coolify's proxy appends the real client address to X-Forwarded-For, so the last entry
    is the one the proxy vouches for; earlier entries are whatever the client claimed.
    """
    route = request.access_route
    if request.headers.get('X-Forwarded-For') and route:
        return route[-1]
    return request.remote_addr or 'unknown'
