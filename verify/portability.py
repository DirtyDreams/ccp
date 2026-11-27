"""Kryterium wsparcia: moduł się importuje i serwer wtyczki startuje.

Uruchamiane lokalnie i w CI na Linuksie, macOS i Windows. Reszta funkcji jest
best-effort i opisana w README — ten skrypt sprawdza tylko ten próg.

``python verify/portability.py`` → kod 0 albo wyjątek z nazwą kroku, który padł.
"""

from __future__ import annotations

import importlib.util
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STEPS: list[str] = []


def step(name: str):
    def wrap(fn):
        STEPS.append(name)
        try:
            fn()
        except Exception:
            print(f"FAIL {name}", file=sys.stderr)
            traceback.print_exc()
            raise SystemExit(1)
        print(f"ok   {name}")

    return wrap


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path, submodule_search_locations=[str(path.parent)])
    if spec is None or spec.loader is None:
        raise ImportError(f"nie można załadować {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@step(f"import __init__ ({sys.platform})")
def _import_package():
    mod = load("plugin_portability_probe", ROOT / "__init__.py")
    assert hasattr(mod, "register"), "wtyczka nie eksportuje register()"


@step("start serwera: router dashboardu powstaje")
def _start_server():
    api = load("plugin_portability_api", ROOT / "dashboard" / "plugin_api.py")
    assert getattr(api, "router", None) is not None, "FastAPI nie ma routera — serwer wtyczki nie wystartuje"


@step("status odpowiada bez wyjątku")
def _status_answers():
    svc = load("plugin_portability_service", ROOT / "dashboard" / "service.py")
    status = svc.collect_status()
    assert isinstance(status, dict) and "state" in status, "collect_status nie zwrócił stanu"
    print(f"     state={status.get('state')} unit={status.get('unit')}")

print(f"portability: {len(STEPS)} kroków, wszystko zielone")
