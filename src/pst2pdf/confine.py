"""Run a program that can open its own files and the system's, and no others.

``python -I -S confine.py DIR -- COMMAND...`` gives up the right to open
anything except *DIR* (read and write) and the system folders (read), then
becomes COMMAND. The kernel enforces it (Landlock, Linux 5.13 and later), for
COMMAND and everything it starts, and nothing can take it back.

convert.py starts LibreOffice this way. LibreOffice reads files a document
names: an RTF with an ``INCLUDEPICTURE`` field pulled another message's
finished page out of the work folder and into its own, in text too small to
see, whatever the settings about updating links said. An attachment comes
from anyone who sent mail, so what it can name must not matter.

Run as a script, on its own, so it imports nothing from pst2pdf.
"""

from __future__ import annotations

import ctypes
import os
import platform
import stat
import struct
import sys

# The same numbers on every architecture Linux has added since 2021.
_CREATE_RULESET, _ADD_RULE, _RESTRICT_SELF = 444, 445, 446
_PR_SET_NO_NEW_PRIVS = 38
_RULE_PATH_BENEATH = 1

EXECUTE, WRITE_FILE, READ_FILE, READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
REMOVE_FILE, MAKE_SOCK = 1 << 5, 1 << 9
TRUNCATE, IOCTL_DEV = 1 << 14, 1 << 15
_FILE_RIGHTS = EXECUTE | WRITE_FILE | READ_FILE | TRUNCATE | IOCTL_DEV
READ = EXECUTE | READ_FILE | READ_DIR

#: Programs, libraries, fonts and configuration. No mail is ever under these.
SYSTEM_DIRS = (
    "/usr", "/bin", "/sbin", "/lib", "/lib64", "/opt", "/etc", "/proc", "/sys",
    "/var/cache/fontconfig", "/var/lib/libreoffice",
)
DEVICES = ("/dev/null", "/dev/zero", "/dev/full", "/dev/random", "/dev/urandom")
#: LibreOffice puts a socket here whatever TMPDIR says. Making one is allowed,
#: reading anything is not: the work folder is usually under /tmp.
SOCKET_DIRS = ("/tmp", "/var/tmp")

_libc = None


def _syscall(number: int, *args) -> int:
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL(None, use_errno=True)
    result = _libc.syscall(ctypes.c_long(number), *args)
    if result < 0:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
    return result


def abi() -> int:
    """The kernel's Landlock version, 0 where there is none."""
    if platform.system() != "Linux":
        return 0
    try:
        return _syscall(_CREATE_RULESET, None, ctypes.c_size_t(0), ctypes.c_uint32(1))
    except (OSError, AttributeError):
        return 0


def _handled(version: int) -> int:
    """Every file right this kernel knows: what is not granted is refused."""
    bits = 13 + (version >= 2) + (version >= 3)
    rights = (1 << bits) - 1
    return rights | IOCTL_DEV if version >= 5 else rights


def restrict(writable: str, program: str = "") -> None:
    """Give up every file but *writable*, the system's, and *program* itself."""
    version = abi()
    if not version:
        raise OSError("this kernel has no Landlock")
    handled = _handled(version)
    attr = struct.pack("=Q", handled)
    ruleset = _syscall(_CREATE_RULESET, attr, ctypes.c_size_t(len(attr)), ctypes.c_uint32(0))

    def allow(path: str, rights: int) -> None:
        try:
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        except OSError:
            return  # not on this system
        try:
            if not stat.S_ISDIR(os.fstat(fd).st_mode):
                rights &= _FILE_RIGHTS
            rule = struct.pack("=Qi", rights & handled, fd)
            _syscall(_ADD_RULE, ctypes.c_int(ruleset), ctypes.c_int(_RULE_PATH_BENEATH), rule, ctypes.c_uint32(0))
        finally:
            os.close(fd)

    allow(writable, handled)
    for path in SYSTEM_DIRS:
        allow(path, READ)
    if program:
        allow(program, EXECUTE | READ_FILE)
    for path in DEVICES:
        allow(path, READ_FILE | WRITE_FILE | TRUNCATE | IOCTL_DEV)
    for path in SOCKET_DIRS:
        allow(path, MAKE_SOCK | REMOVE_FILE)
    if _libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "no_new_privs")
    _syscall(_RESTRICT_SELF, ctypes.c_int(ruleset), ctypes.c_uint32(0))
    os.close(ruleset)


def command(writable, argv: list[str]) -> list[str]:
    """*argv*, confined to *writable*."""
    return [sys.executable, "-I", "-S", os.path.abspath(__file__), str(writable), "--", *argv]


def main(args: list[str]) -> int:
    if len(args) < 3 or args[1] != "--":
        print("usage: confine.py DIR -- COMMAND...", file=sys.stderr)
        return 2
    try:
        restrict(args[0], args[2])
        os.execvp(args[2], args[2:])
    except OSError as exc:  # never run the command unconfined
        print(f"could not confine {args[2]}: {exc}", file=sys.stderr)
    return 126


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
