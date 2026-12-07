"""In-flight markers: one small file per bot turn that is running right now.

A restart that lands mid-turn kills the turn, and the turn re-runs from scratch on
the next start, repeating whatever it had already written or sent. So anything that
restarts the bots (a deploy script, an upgrade) should read this directory first
and wait, up to a cap, until no marker is left.

A marker must never break a turn: every failure here is swallowed. A crashed
process leaves its marker behind, so a reader should ignore markers whose pid is
gone or that are older than its cap.
"""
import os
import threading
import time
from contextlib import contextmanager

DIR = os.path.join(os.environ.get("CRM_STATE_DIR", "/var/lib/crm"), "busy")


@contextmanager
def busy(kind):
    """`with busy("email"):` around one turn. File name: <kind>.<pid>.<thread>."""
    path = None
    try:
        os.makedirs(DIR, exist_ok=True)
        path = os.path.join(DIR, f"{kind}.{os.getpid()}.{threading.get_ident()}")
        with open(path, "w") as f:
            f.write(str(int(time.time())))
    except OSError:
        path = None
    try:
        yield
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass
