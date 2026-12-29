"""Running out of memory or disk space, told apart from a bad file.

When memory runs short the kernel kills a worker process, and every job its
pool held fails with it, however small. A full disk fails whatever is being
written at that moment. Either way the files are fine, so the work is done
again one job at a time (:func:`alone`) once nothing else is running, and what
still fails is reported as a shortage of the computer's, never as a file that
could not be converted.
"""

from __future__ import annotations

import errno
import shutil
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

MEMORY, DISK = "memory", "disk"

#: Below this much free space a failure is put down to the disk: LibreOffice
#: and Pillow do not say why they could not write a file.
LOW_DISK = 32 * 1024 * 1024

_DISK_ERRNOS = {errno.ENOSPC, errno.EDQUOT}
_MEMORY_ERRNOS = {errno.ENOMEM, errno.EAGAIN}

#: For a page, so nothing here may read as advice to whoever receives it.
REASONS = {
    MEMORY: "the computer making this PDF ran out of memory while converting this file, or the converter stopped without a reason; "
    "the file itself may be fine",
    DISK: "the computer making this PDF ran out of disk space while converting this file; the file itself may be fine",
}


class Shortage(Exception):
    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


def kind(exc: BaseException | None) -> str:
    """MEMORY, DISK, or "" for a failure that is the file's own."""
    for _ in range(10):
        if exc is None:
            break
        if isinstance(exc, Shortage):
            return exc.kind
        if isinstance(exc, (MemoryError, BrokenProcessPool)):
            return MEMORY
        if isinstance(exc, OSError) and exc.errno in _DISK_ERRNOS:
            return DISK
        if isinstance(exc, OSError) and exc.errno in _MEMORY_ERRNOS:
            return MEMORY
        if isinstance(exc, RuntimeError) and "can't start new thread" in str(exc):
            return MEMORY
        exc = exc.__cause__
    return ""


def disk_is_full(folder: Path) -> bool:
    try:
        return shutil.disk_usage(folder).free < LOW_DISK
    except OSError:
        return False


def alone(fn: Callable, *args, context=None):
    """Run *fn* in a process of its own, so that if it is killed nothing else is."""
    with ProcessPoolExecutor(max_workers=1, mp_context=context) as pool:
        return pool.submit(fn, *args).result()
