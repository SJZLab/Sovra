"""FTF-TEST-TMPDIR-F1: a task suite's own `ftf*` temporary directories are removed when it exits.

The task suites make their scratch directories with `tempfile.mkdtemp(prefix="ftf...")` and used
to leave them all behind (47,000 under /tmp on one relay host). Importing this module, once, near
the top of a suite records every directory `tempfile.mkdtemp` makes in that process whose name
starts with `ftf` (the suites' own prefixes; anything else is left alone) and removes them when the
process exits normally. It changes no path and no result: the directories exist, where they did,
for the whole run, and only disappear at exit.

It is also the check: after removing them, any recorded directory that still exists is reported
(`FAIL [FTF-TEST-TMPDIR-F1] ...`) and the process exits 1, so a suite that leaks its own scratch
directories goes RED. A run killed by a signal or a timeout cannot clean up (nothing can); each
child process that is itself a suite (a fault re-run) cleans its own.
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile

PREFIX = "ftf"
_made: list[str] = []
_real_mkdtemp = tempfile.mkdtemp


def _mkdtemp(suffix: str | None = None, prefix: str | None = None, dir: str | None = None) -> str:
    path = _real_mkdtemp(suffix, prefix, dir)
    if os.path.basename(path).startswith(PREFIX):
        _made.append(path)
    return path


def made() -> list[str]:
    """The `ftf*` directories this process made, in order."""
    return list(_made)


def leftovers() -> list[str]:
    """Those of them that still exist."""
    return [path for path in _made if os.path.lexists(path)]


def _writable(function: object, path: str, _exc: BaseException) -> None:
    """rmtree could not remove `path`: give its directory back write permission and retry once
    (a suite may leave a read-only directory; a non-root runner could not remove it otherwise)."""
    try:
        os.chmod(os.path.dirname(path), 0o700)
        if os.path.isdir(path) and not os.path.islink(path):
            os.chmod(path, 0o700)
            shutil.rmtree(path, ignore_errors=True)
        else:
            os.unlink(path)
    except OSError:
        pass


def cleanup() -> list[str]:
    """Remove every recorded directory; return the ones that could not be removed."""
    for path in reversed(_made):
        if os.path.lexists(path):
            shutil.rmtree(path, onexc=_writable)
    return leftovers()


def _at_exit() -> None:
    left = cleanup()
    if left:
        print(
            f"FAIL [FTF-TEST-TMPDIR-F1] {len(left)} scratch directories left behind: {left[:3]}",
            file=sys.stderr,
            flush=True,
        )
        sys.stdout.flush()
        os._exit(1)


if tempfile.mkdtemp is not _mkdtemp and getattr(tempfile.mkdtemp, "__module__", "") != __name__:
    tempfile.mkdtemp = _mkdtemp  # type: ignore[assignment]
    atexit.register(_at_exit)
