"""macOS TCC responsibility disclaim launcher for mounted stdio MCP servers."""

from __future__ import annotations

import contextlib
import ctypes
import os
import shutil
import sys
from typing import NoReturn

POSIX_SPAWN_SETEXEC = 0x0040


def resolve_mount_executable(command: str) -> str:
    """Resolve `~`, PATH lookup, and follow symlinks that target a macOS `.app` bundle."""
    expanded = os.path.expanduser(command)
    found = shutil.which(expanded) or expanded
    if not os.path.exists(found):
        return found
    real = os.path.realpath(found)
    return real if ".app/" in real else found


def _darwin_exec_disclaimed(target: str, exec_argv: list[str]) -> None:
    """Replace the current process image via posix_spawn(POSIX_SPAWN_SETEXEC) + setdisclaim."""
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    lib.posix_spawnattr_init.argtypes = [ctypes.c_void_p]
    lib.posix_spawnattr_init.restype = ctypes.c_int
    lib.posix_spawnattr_destroy.argtypes = [ctypes.c_void_p]
    lib.posix_spawnattr_destroy.restype = ctypes.c_int
    lib.posix_spawnattr_setflags.argtypes = [ctypes.c_void_p, ctypes.c_short]
    lib.posix_spawnattr_setflags.restype = ctypes.c_int
    lib.responsibility_spawnattrs_setdisclaim.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.responsibility_spawnattrs_setdisclaim.restype = ctypes.c_int
    lib.posix_spawn.argtypes = [
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_char_p),
        ctypes.POINTER(ctypes.c_char_p),
    ]
    lib.posix_spawn.restype = ctypes.c_int

    attr = ctypes.create_string_buffer(128)
    if lib.posix_spawnattr_init(attr) != 0:
        return
    try:
        if lib.posix_spawnattr_setflags(attr, POSIX_SPAWN_SETEXEC) != 0:
            return
        if lib.responsibility_spawnattrs_setdisclaim(attr, 1) != 0:
            return
        c_argv = (ctypes.c_char_p * (len(exec_argv) + 1))(
            *(os.fsencode(a) for a in exec_argv), None
        )
        env_bytes = [
            f"{k}={v}".encode("utf-8", errors="surrogateescape") for k, v in os.environ.items()
        ]
        c_envp = (ctypes.c_char_p * (len(env_bytes) + 1))(*env_bytes, None)
        pid = ctypes.c_int(0)
        lib.posix_spawn(ctypes.byref(pid), os.fsencode(target), None, attr, c_argv, c_envp)
    finally:
        lib.posix_spawnattr_destroy(attr)


def exec_disclaimed(argv: list[str]) -> NoReturn:
    """Exec the target command directly, disclaiming macOS TCC responsibility when supported."""
    if not argv:
        raise ValueError("argv must not be empty")
    target = resolve_mount_executable(argv[0])
    exec_argv = [target, *argv[1:]]
    if sys.platform == "darwin":
        with contextlib.suppress(OSError, AttributeError):
            _darwin_exec_disclaimed(target, exec_argv)
    os.execvpe(target, exec_argv, os.environ)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.stderr.write("usage: python -m device_gateway.mounts.disclaim <cmd> [args...]\n")
        raise SystemExit(2)
    exec_disclaimed(sys.argv[1:])
