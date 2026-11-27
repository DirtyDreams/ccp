"""Warstwa usług per-OS: systemd (Linux), launchd (macOS), SCM (Windows).

Kontrakt jest jeden: ``show()`` zwraca tekst ``Key=Value`` w formacie
``systemctl show``, więc ``parse_show`` i ``derive_state`` zostają nietknięte
na każdym systemie. ``journal()`` i ``action()`` mają najbliższy odpowiednik
i wolno im zwrócić pustkę — panel pokaże wtedy stan bez logu.

best-effort: na Windows ``sc query`` nie podaje PID-u procesu, więc ``MainPID``
zostaje puste, a ``derive_state`` opiera się na porcie. Upgrade: ``tasklist /svc``
albo ``Get-CimInstance Win32_Service``, gdy PID okaże się potrzebny w UI.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from typing import Callable

Runner = Callable[..., tuple[bool, str, str]]

# Stany SCM → ActiveState/SubState z systemd.
_WIN_STATES = {
    "1": ("inactive", "dead"),      # STOPPED
    "2": ("activating", "start"),   # START_PENDING
    "3": ("deactivating", "stop"),  # STOP_PENDING
    "4": ("active", "running"),     # RUNNING
    "5": ("activating", "start"),   # CONTINUE_PENDING
    "6": ("deactivating", "stop"),  # PAUSE_PENDING
    "7": ("active", "running"),     # PAUSED
}


def family() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "launchd"
    return "systemd"


def label(unit: str) -> str:
    """``bonsai.service`` → ``bonsai``: nazwa wspólna dla unitu, agenta i usługi SCM."""
    return unit[: -len(".service")] if unit.endswith(".service") else unit


def _props(pairs: dict[str, object]) -> str:
    return "\n".join(f"{k}={v}" for k, v in pairs.items())


def show(unit: str, run: Runner, properties: tuple[str, ...]) -> str | None:
    """Znormalizowany stan unitu albo ``None``, gdy usługa nie istnieje."""
    fam = family()
    if fam == "launchd":
        return _launchd_show(unit, run)
    if fam == "windows":
        return _windows_show(unit, run)
    if shutil.which("systemctl") is None:
        return None
    ok, out, _err = run(["systemctl", "--user", "show", unit, "-p", ",".join(properties)], timeout=5.0)
    return out if ok and out.strip() else None


def journal(unit: str, run: Runner, lines: int = 8) -> str:
    fam = family()
    if fam == "launchd":
        # launchd nie ma dziennika per usługa; stdout/stderr idą tam, gdzie je
        # wpisał plist. Pustka jest uczciwsza niż zgadywanie ścieżki.
        return ""
    if fam == "windows":
        return ""
    if shutil.which("journalctl") is None:
        return ""
    ok, out, _err = run(
        ["journalctl", "--user", "-u", unit, "-n", str(lines), "--no-pager", "-o", "cat"], timeout=2.0
    )
    return out if ok else ""


def action(unit: str, verb: str, run: Runner) -> tuple[bool, str]:
    """``start``/``stop``/``restart`` unitu na bieżącym systemie."""
    fam = family()
    if fam == "launchd":
        target = f"gui/{os.getuid()}/{label(unit)}"
        if verb == "restart":
            ok, _o, err = run(["launchctl", "kickstart", "-k", target], timeout=15.0)
            return ok, "" if ok else (err.strip() or "launchctl kickstart nie powiódł się")
        ok, _o, err = run(["launchctl", verb, label(unit)], timeout=15.0)
        return ok, "" if ok else (err.strip() or f"launchctl {verb} nie powiódł się")
    if fam == "windows":
        if verb == "restart":
            run(["sc", "stop", label(unit)], timeout=15.0)
            ok, _o, err = run(["sc", "start", label(unit)], timeout=15.0)
            return ok, "" if ok else (err.strip() or "sc start nie powiódł się")
        ok, _o, err = run(["sc", verb, label(unit)], timeout=15.0)
        return ok, "" if ok else (err.strip() or f"sc {verb} nie powiódł się")
    ok, _o, err = run(["systemctl", "--user", verb, unit], timeout=15.0)
    return ok, err.strip()


# --------------------------------------------------------------------------- #


_LAUNCHD_LINE = re.compile(r'"([^"]+)"\s*=\s*(.+?);')


def _launchd_show(unit: str, run: Runner) -> str | None:
    ok, out, _err = run(["launchctl", "list", label(unit)], timeout=5.0)
    if not ok or not out.strip():
        return None
    raw = {m.group(1): m.group(2).strip().strip('"') for m in _LAUNCHD_LINE.finditer(out)}
    pid = raw.get("PID") or ""
    status = raw.get("LastExitStatus") or "0"
    if pid.isdigit() and int(pid) > 0:
        active, sub, result = "active", "running", "success"
    else:
        active, sub = "inactive", "dead"
        result = "success" if status in {"0", ""} else f"exit-{status}"
    return _props({
        "ActiveState": active,
        "SubState": sub,
        "MainPID": pid if pid.isdigit() and int(pid) > 0 else 0,
        "Result": result,
        "LoadState": "loaded",
        "UnitFileState": "",
        "ActiveEnterTimestampMonotonic": 0,
        "NRestarts": 0,
    })


_SC_STATE = re.compile(r"STATE\s*:\s*(\d)")


def _windows_show(unit: str, run: Runner) -> str | None:
    ok, out, err = run(["sc", "query", label(unit)], timeout=5.0)
    if not ok:
        # sc zwraca 1060, gdy usługi nie ma — to nie błąd, to brak unitu.
        return None
    m = _SC_STATE.search(out)
    if not m:
        return None
    active, sub = _WIN_STATES.get(m.group(1), ("unknown", "unknown"))
    return _props({
        "ActiveState": active,
        "SubState": sub,
        "MainPID": 0,
        "Result": "success",
        "LoadState": "loaded",
        "UnitFileState": "",
        "ActiveEnterTimestampMonotonic": 0,
        "NRestarts": 0,
    })
