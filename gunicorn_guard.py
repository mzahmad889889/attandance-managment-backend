"""Keep the API answering when clients misbehave, and bring it back if it freezes anyway.

Both layers are switched on from gunicorn.conf.py.

1. A read timeout on every connection. Port 5000 has been reachable from the internet and
   scanners connect to it directly. gunicorn 26's gthread worker waits up to 5 s for a new
   connection's first byte without tying up a thread, but once a byte arrives the thread
   reads the rest of the request from a blocking socket with no time limit. A client that
   sends half a request and goes quiet holds that thread for good; with 4 threads, four
   such clients stop the API without logging anything. Reproduced on 2026-09-14 against
   gunicorn 26.2.0's own request handler: a login-style request got no answer behind four
   stalled connections, and was answered in 1.5 s once reads had a timeout.

2. A watchdog in the master process. A frozen worker keeps heart-beating, so gunicorn's
   own worker timeout never fires. The watchdog asks the API for "/" the way a browser
   would and, after several misses in a row, kills the worker so the master starts a fresh
   one. Nobody has to notice the freeze and press Restart.
"""
import logging
import os
import re
import signal
import socket
import threading
import time

READ_TIMEOUT = float(os.environ.get('WEB_READ_TIMEOUT', '30'))
PROBE_USER_AGENT = 'attendance-watchdog'

_OFF = ('0', 'false', 'no', 'off')
_installed = {'read_timeout': None, 'probe_filter': False}


def install_read_timeout(seconds=READ_TIMEOUT):
    """Give every connection the gthread worker serves a per-read socket timeout.

    Wraps gunicorn's TConn.init, which runs in the request thread right after the socket is
    switched to blocking mode. Returns False rather than raising if gunicorn's internals
    have moved: an upgrade then degrades to the old behaviour instead of an API that will
    not start. requirements.txt pins the gunicorn version this was tested against.
    """
    if _installed['read_timeout'] is not None:
        return True
    try:
        from gunicorn.workers import gthread
        original = gthread.TConn.init
    except (ImportError, AttributeError):
        return False

    def init(self):
        original(self)
        self.sock.settimeout(seconds)

    gthread.TConn.init = init
    logging.getLogger('gunicorn.error').addFilter(_StalledClientFilter(seconds))
    _installed['read_timeout'] = seconds
    return True


def read_timeout_installed():
    return _installed['read_timeout'] is not None


class _StalledClientFilter(logging.Filter):
    """Report a timed-out read as one line instead of a stack trace.

    gunicorn logs it as "Socket error processing request." with a full traceback, and
    scanners would bury real errors under them.
    """

    def __init__(self, seconds):
        super().__init__()
        self.seconds = seconds

    def filter(self, record):
        exc = record.exc_info[1] if record.exc_info else None
        if isinstance(exc, TimeoutError) and str(record.msg).startswith('Socket error processing request'):
            record.msg = 'Closed a connection that went silent for %gs in the middle of a request.'
            record.args = (self.seconds,)
            record.exc_info = None
            record.exc_text = None
            record.levelno = logging.INFO
            record.levelname = 'INFO'
        return True


class _MachineKeyFilter(logging.Filter):
    """Hide the secret in a face machine's address (/api/hik/<key>) from the access log."""

    def filter(self, record):
        args = record.args
        if isinstance(args, dict):
            for name, value in list(args.items()):
                if isinstance(value, str) and '/api/hik/' in value:
                    args[name] = re.sub(r'/api/hik/[^\s?"]+', '/api/hik/***', value)
        return True


class _ProbeFilter(logging.Filter):
    """Keep the watchdog's own requests out of the access log."""

    def filter(self, record):
        args = record.args
        return not (isinstance(args, dict) and PROBE_USER_AGENT in args.values())


def hide_probe_from_access_log():
    """Must run before workers fork, since they write the access log."""
    if not _installed['probe_filter']:
        logging.getLogger('gunicorn.access').addFilter(_ProbeFilter())
        logging.getLogger('gunicorn.access').addFilter(_MachineKeyFilter())
        _installed['probe_filter'] = True


class Watchdog:
    """Kill the worker when the API stops answering, so the master starts a fresh one."""

    def __init__(self, arbiter, port, interval=20.0, timeout=10.0, misses=3, grace=120.0,
                 clock=time.monotonic):
        self.arbiter = arbiter
        self.port = port
        self.interval = interval
        self.timeout = timeout
        self.misses_allowed = misses
        self.grace = grace
        self.clock = clock
        self.misses = 0
        # The first worker may still be importing the app and loading the database.
        self.quiet_until = clock() + grace

    def probe(self):
        """True if the API sends back any HTTP response within the timeout.

        Uses a bare socket to a numeric address: no name lookup and no shared locks, since
        this runs in the master, which forks new workers.
        """
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        try:
            s.connect(('127.0.0.1', self.port))
            s.sendall(('GET / HTTP/1.1\r\nHost: localhost\r\nUser-Agent: %s\r\n'
                       'Connection: close\r\n\r\n' % PROBE_USER_AGENT).encode())
            return s.recv(12).startswith(b'HTTP/')
        except OSError:
            return False
        finally:
            s.close()

    def step(self):
        """Probe once and act on it. Returns 'grace', 'ok', 'miss' or 'restart'."""
        if self.clock() < self.quiet_until:
            return 'grace'
        if self.probe():
            self.misses = 0
            return 'ok'

        self.misses += 1
        if self.misses < self.misses_allowed:
            self.arbiter.log.warning('Watchdog: no answer from the API within %gs (%d of %d)',
                                     self.timeout, self.misses, self.misses_allowed)
            return 'miss'

        pids = list(self.arbiter.WORKERS)
        self.arbiter.log.critical('Watchdog: the API missed %d checks in a row; killing worker %s '
                                  'so a fresh one starts', self.misses, pids)
        # SIGKILL, not SIGTERM: a worker whose threads are stuck cannot exit gracefully.
        sig = getattr(signal, 'SIGKILL', signal.SIGTERM)
        for pid in pids:
            self.arbiter.kill_worker(pid, sig)
        self.misses = 0
        self.quiet_until = self.clock() + self.grace
        return 'restart'

    def run(self):
        while True:
            try:
                self.step()
            except Exception:
                self.arbiter.log.exception('Watchdog check failed')
            time.sleep(self.interval)


def start_watchdog(arbiter, port):
    if os.environ.get('WATCHDOG', '1').strip().lower() in _OFF:
        arbiter.log.info('Watchdog disabled by WATCHDOG=%s', os.environ.get('WATCHDOG'))
        return None
    dog = Watchdog(arbiter, port)
    threading.Thread(target=dog.run, name='api-watchdog', daemon=True).start()
    arbiter.log.info('Watchdog checking http://127.0.0.1:%d/ every %gs', port, dog.interval)
    return dog
