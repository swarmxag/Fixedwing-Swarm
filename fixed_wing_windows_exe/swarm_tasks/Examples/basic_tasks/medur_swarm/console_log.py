"""A file copy of everything the swarm prints to the console.

The server keeps `skybrushd.log` through a RotatingFileHandler
(Xag-Server/src/flockwave/server/ext/logging.py). The swarm had no equivalent:
it reports through ~350 bare `print()` calls, so a crash, a closed terminal or
a console scrollback that had already wrapped took the whole flight's
diagnostics with it -- the `[bot-sync]`, `[link]`, `[fence]`, `[airborne]` and
`[waypoint-advance]` lines that every post-flight question is answered from.

Rather than convert 350 call sites to `logging` (a large diff across every
module, and one that would silently drop any print added later), this wraps
sys.stdout/sys.stderr in a tee: the console still gets exactly what it got
before, byte for byte, and a timestamped copy goes to
config.CONSOLE_LOG_DIR/swarm_console_<date>_<time>.log. Nothing that prints
needs to know, including third-party code (dronekit, matplotlib) and anything
added after this was written.

Rotation and the on-disk format come from the same RotatingFileHandler the
server uses, so the two logs read alike and a long flight cannot fill the
disk: with BOT_SYNC_DEBUG on, five bots emit roughly 5 KB/s (~18 MB/h).

Design notes:
  * Writes are assembled into whole lines before being logged, because `print`
    emits the text and its newline as two separate write() calls, and many
    threads (task loops, dronekit listeners, distance_log, link_monitor) print
    concurrently. A per-stream buffer under one lock keeps lines intact
    instead of interleaving them mid-sentence.
  * A reentrancy guard drops anything printed from inside the logging path
    itself, so a failure while writing the log cannot recurse forever.
  * sys.stdout is None in a windowed PyInstaller build (the release .exe), so
    the console half is optional: the file is still written.
  * Never raises. A logging problem must not take down a flight; the tee falls
    back to the plain console.
"""

import logging
import os
import sys
import threading
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler

from medur_swarm import config

_LOGGER_NAME = "medur_swarm.console"

_started = False
_lock = threading.Lock()
_local = threading.local()
_saved = {}  # "stdout"/"stderr" -> the stream replaced, for stop()
_path = None


class _Tee:
    """File-like proxy: forwards to `stream` (may be None) and to `logger`.

    Only the handful of attributes real code touches are implemented; the rest
    are delegated to the wrapped stream so a library probing for `encoding`,
    `isatty()` or `fileno()` sees the console's own answer.
    """

    def __init__(self, stream, logger, tag):
        self._stream = stream
        self._logger = logger
        self._tag = tag  # "" for stdout, "stderr" marker for stderr
        self._buffer = ""

    # --- console half -----------------------------------------------------
    def write(self, text):
        if self._stream is not None:
            try:
                self._stream.write(text)
            except Exception:
                pass  # a dead console must not stop the log
        self._log(text)
        return len(text)

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def flush(self):
        if self._stream is not None:
            try:
                self._stream.flush()
            except Exception:
                pass

    # --- file half --------------------------------------------------------
    def _log(self, text):
        if not text:
            return
        # Inside the logging path already: writing again would recurse.
        if getattr(_local, "busy", False):
            return
        try:
            _local.busy = True
            with _lock:
                self._buffer += text
                if "\n" not in self._buffer:
                    # Hold a partial line; `print` writes the newline next.
                    # Flush an over-long fragment so a progress bar or a
                    # prompt that never ends in a newline still reaches disk.
                    if len(self._buffer) < 8192:
                        return
                    lines, self._buffer = [self._buffer], ""
                else:
                    *lines, self._buffer = self._buffer.split("\n")
            for line in lines:
                if line.strip():
                    self._logger.info(
                        "%s%s", self._tag, line.rstrip("\r")
                    )
        except Exception:
            pass
        finally:
            _local.busy = False

    # --- compatibility ----------------------------------------------------
    def isatty(self):
        try:
            return bool(self._stream is not None and self._stream.isatty())
        except Exception:
            return False

    def fileno(self):
        if self._stream is None:
            raise OSError("no console attached")
        return self._stream.fileno()

    @property
    def encoding(self):
        return getattr(self._stream, "encoding", "utf-8")

    def __getattr__(self, name):
        # Anything not defined above (buffer, errors, mode, ...) comes from
        # the real stream; AttributeError if there isn't one.
        if self._stream is None:
            raise AttributeError(name)
        return getattr(self._stream, name)


def _build_logger(folder):
    """A logger writing folder/swarm_console_<stamp>.log, or None on failure."""
    os.makedirs(folder, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(folder, f"swarm_console_{stamp}.log")
    handler = RotatingFileHandler(
        path,
        maxBytes=int(config.CONSOLE_LOG_MAX_BYTES),
        backupCount=int(config.CONSOLE_LOG_BACKUPS),
        encoding="utf-8",
        delay=False,
    )
    # Same shape as the distance logs' timestamps (HH:MM:SS.mmm), so console
    # lines can be lined up against uav*_distance_*.csv by eye. datefmt is
    # deliberately left unset: passing one makes logging skip the milliseconds
    # entirely; only without it does default_msec_format apply, which is where
    # the ".mmm" comes from (see logging.Formatter.formatTime).
    formatter = logging.Formatter("%(asctime)s %(message)s")
    formatter.default_time_format = "%H:%M:%S"
    formatter.default_msec_format = "%s.%03d"
    formatter.converter = time.localtime
    handler.setFormatter(formatter)

    logger = logging.getLogger(_LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False  # never back out to the root handler -> console
    for old in list(logger.handlers):
        logger.removeHandler(old)
        try:
            old.close()
        except Exception:
            pass
    logger.addHandler(handler)
    return logger, path


def start():
    """Tee stdout/stderr into the console log. Safe to call more than once;
    does nothing when config.CONSOLE_LOG_ENABLED is False."""
    global _started, _path
    if _started or not config.CONSOLE_LOG_ENABLED:
        return
    _started = True
    try:
        # logging must not print its own failures onto the stream we wrap.
        logging.raiseExceptions = False
        logger, path = _build_logger(config.CONSOLE_LOG_DIR)
        _path = path
        for name in ("stdout", "stderr"):
            stream = getattr(sys, name, None)
            if isinstance(stream, _Tee):
                continue
            _saved[name] = stream
            tag = "" if name == "stdout" else "[stderr] "
            setattr(sys, name, _Tee(stream, logger, tag))
        print("[console-log] writing", path)
    except Exception as e:
        _started = False
        # Printed to the real console: the tee isn't installed at this point.
        print("[console-log] disabled --", e)


def stop():
    """Restore the original streams and close the file (tests; shutdown)."""
    global _started, _path
    for name, stream in list(_saved.items()):
        current = getattr(sys, name, None)
        if isinstance(current, _Tee):
            try:
                current.flush()
            except Exception:
                pass
            setattr(sys, name, stream)
        _saved.pop(name, None)
    logger = logging.getLogger(_LOGGER_NAME)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    _started = False
    _path = None


def path():
    """The log file currently being written, or None."""
    return _path
