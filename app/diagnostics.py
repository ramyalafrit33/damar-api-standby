"""Why did the API die?  Write the answer somewhere the panel can read.

Enabled by importing and calling install() as the very first thing in app/main.py.
Everything here is best-effort: any failure is swallowed, because diagnostics must
never be the reason the platform fails to boot.
"""
from __future__ import annotations

import atexit
import faulthandler
import logging
import logging.handlers
import os
import signal
import sys
import threading
import time
from pathlib import Path

LOG_NAME = "api.log"
SAMPLER_SECONDS = 30


def _log_dir() -> Path:
    base = Path(os.environ.get("DAMAR_DATA_DIR", "./data")).resolve()
    path = base / "logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _rss_kb() -> int:
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except Exception:  # noqa: BLE001
        pass
    return 0


def _sampler(log: logging.Logger) -> None:
    """The only thing that survives an OOM kill: a line every 30s saying how big we were.

    A SIGKILL cannot be caught, so nothing logs at the moment of death. What the file
    shows instead is the last reading before the silence, which is enough to tell a
    memory kill from a traceback (the traceback would be in the same file).
    """
    while True:
        try:
            log.info(
                "alive rss_mb=%.1f threads=%s pid=%s",
                _rss_kb() / 1024.0,
                threading.active_count(),
                os.getpid(),
            )
        except Exception:  # noqa: BLE001
            pass
        time.sleep(SAMPLER_SECONDS)


def install() -> logging.Logger:
    log = logging.getLogger("damar.diagnostics")
    try:
        directory = _log_dir()
        handler = logging.handlers.RotatingFileHandler(
            directory / LOG_NAME, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
        )
        root = logging.getLogger()
        root.addHandler(handler)
        if root.level > logging.INFO or root.level == logging.NOTSET:
            root.setLevel(logging.INFO)
        for noisy in ("uvicorn.access", "uvicorn.error"):
            logging.getLogger(noisy).addHandler(handler)

        # Fatal signals and segfaults: a real traceback on disk, not a blank console.
        fh = open(directory / "faulthandler.log", "a", encoding="utf-8")  # noqa: SIM115
        faulthandler.enable(file=fh, all_threads=True)

        def _on_term(signum, _frame):
            log.warning("received signal %s (%s) pid=%s", signum, signal.Signals(signum).name, os.getpid())
            faulthandler.dump_traceback(file=fh, all_threads=True)
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _on_term)
            except Exception:  # noqa: BLE001
                pass

        def _excepthook(exc_type, exc, tb):
            log.critical("uncaught exception", exc_info=(exc_type, exc, tb))

        def _thread_excepthook(args):
            log.critical(
                "uncaught exception in thread %s",
                getattr(args.thread, "name", "?"),
                exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
            )

        sys.excepthook = _excepthook
        threading.excepthook = _thread_excepthook
        atexit.register(lambda: log.info("clean exit pid=%s", os.getpid()))

        threading.Thread(target=_sampler, args=(log,), daemon=True, name="damar-diagnostics").start()
        log.info("diagnostics installed: %s", directory / LOG_NAME)
    except Exception:  # noqa: BLE001
        logging.getLogger("damar").exception("diagnostics could not be installed")
    return log
