"""
runtime_log.py — Tee console output to a rotating log file.

Unattended runs (the daemon clipping overnight) lose all their history when the
terminal closes. This mirrors everything printed to a timestamped file under logs/
so you can see what happened. No existing print() calls need to change; stdout and
stderr are wrapped, so all output is captured automatically.

Usage (at process start):
    from runtime_log import setup_logging
    setup_logging("daemon")
"""

import sys
from pathlib import Path
from datetime import datetime


class _Tee:
    """Write to the real stream and a log file at once."""
    def __init__(self, stream, fh):
        self._stream = stream
        self._fh = fh

    def write(self, data):
        self._stream.write(data)
        try:
            self._fh.write(data)
            self._fh.flush()
        except Exception:
            pass

    def flush(self):
        self._stream.flush()
        try:
            self._fh.flush()
        except Exception:
            pass

    def isatty(self):
        return getattr(self._stream, "isatty", lambda: False)()

    def __getattr__(self, name):
        return getattr(self._stream, name)


def setup_logging(name: str = "daemon", log_dir: str = "logs", max_bytes: int = 5_000_000):
    """Tee stdout/stderr to logs/<name>.log. Rotates once when the file gets big
    (keeps a single <name>.log.old). Returns the log file path."""
    d = Path(log_dir)
    d.mkdir(parents=True, exist_ok=True)
    logfile = d / f"{name}.log"

    # Simple one-file rotation to bound disk use
    try:
        if logfile.exists() and logfile.stat().st_size > max_bytes:
            (d / f"{name}.log.old").unlink(missing_ok=True)
            logfile.replace(d / f"{name}.log.old")
    except Exception:
        pass

    try:
        fh = open(logfile, "a", encoding="utf-8", buffering=1)
        fh.write(f"\n{'=' * 60}\n{datetime.now():%Y-%m-%d %H:%M:%S}  {name} started\n{'=' * 60}\n")
    except Exception:
        return None

    sys.stdout = _Tee(sys.stdout, fh)
    sys.stderr = _Tee(sys.stderr, fh)
    return logfile
