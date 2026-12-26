"""How much memory this computer can still give, asked of the system without another package."""

from __future__ import annotations

import ctypes
import re
import subprocess
import sys
from pathlib import Path


def free_memory() -> int | None:
    """Bytes that programs can still take without swapping. None when the system does not say.

    In a container that has a limit of its own, what is left of that limit counts too.
    """
    try:
        if sys.platform == "win32":
            return _windows()
        if sys.platform == "darwin":
            return _macos()
        return _linux(Path("/"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _linux(base: Path) -> int | None:
    found = re.search(r"^MemAvailable:\s+(\d+) kB$", (base / "proc/meminfo").read_text(), re.MULTILINE)
    left = [int(found[1]) * 1024] if found else []
    cgroup = base / "sys/fs/cgroup"
    for limit, used, stat, cache in (
        (cgroup / "memory.max", cgroup / "memory.current", cgroup / "memory.stat", "inactive_file"),
        (
            cgroup / "memory/memory.limit_in_bytes", cgroup / "memory/memory.usage_in_bytes",
            cgroup / "memory/memory.stat", "total_inactive_file",
        ),
    ):
        try:
            allowed = int(limit.read_text())  # "max" when there is no limit
            cached = re.search(rf"^{cache} (\d+)$", stat.read_text(), re.MULTILINE)
            left.append(max(allowed - int(used.read_text()) + (int(cached[1]) if cached else 0), 0))
        except (OSError, ValueError):
            continue
    return min(left, default=None)


def _macos() -> int | None:
    shown = subprocess.run(  # nosec B603 - fixed argv, no shell
        ["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=5, check=True
    ).stdout
    return _macos_pages(shown)


def _macos_pages(shown: str) -> int | None:
    page = re.search(r"page size of (\d+) bytes", shown)
    pages = re.findall(r"^Pages (?:free|inactive|speculative):\s+(\d+)\.$", shown, re.MULTILINE)
    return int(page[1]) * sum(map(int, pages)) if page and pages else None


def _windows() -> int | None:
    class Status(ctypes.Structure):
        _fields_ = [
            ("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
            *((name, ctypes.c_ulonglong) for name in (
                "total", "available", "total_page", "available_page",
                "total_virtual", "available_virtual", "available_extended",
            )),
        ]

    status = Status(length=ctypes.sizeof(Status))
    known = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))  # type: ignore[attr-defined]
    return int(status.available) if known else None
