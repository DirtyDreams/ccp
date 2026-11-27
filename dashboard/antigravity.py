"""Limity i stan subskrypcji Antigravity dla zakładki w DirtyProxy.

Źródło: ``agy -p=/quota --output-format json`` — odpowiada lokalnie, bez inference
i bez zużycia kwoty. Tokenów nie dotykamy: agy trzyma je w keyringu, a my tylko
czytamy to, co sam wypisze na stdout.

Kontrakt ``/quota`` nie jest publikowany, więc każdy brak oczekiwanego kształtu jest
osobnym, nazwanym błędem (``format``), a nie pustą listą — inaczej zmiana w agy
wyglądałaby jak „brak limitów".
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

QUOTA_ARGS: tuple[str, ...] = ("-p=/quota", "--output-format", "json")
DEFAULT_TIMEOUT_S = 20.0
DEFAULT_POLL_MS = 60_000
CACHE_SECONDS = 60.0
# Kolejność i etykiety grup: to, co agy nazywa „Gemini Models" / „Claude and GPT models".
GROUP_LABELS = {"gemini models": "Gemini", "claude and gpt models": "Claude i GPT"}


class QuotaError(RuntimeError):
    """Nie udało się odczytać limitów; ``code`` mówi, na którym etapie."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


def command() -> str:
    """Binarka agy: ustawienie wtyczki, potem zmienna środowiska, potem PATH."""

    return (_setting("antigravity_command") or os.environ.get("ANTIGRAVITY_AGY_COMMAND", "")
            .strip() or "agy")


def poll_ms() -> int:
    raw = str(_setting("antigravity_poll_ms") or "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else DEFAULT_POLL_MS


def _setting(name: str) -> str:
    """Jedno ustawienie z ``plugins.entries.ccp.settings``; brak = pusty string.

    Czyta ten sam plik co ``service.load_settings``, ale nie rozszerza jego
    ``Settings``: trzy nowe pola w dataclassie zmieniłyby kontrakt testów usługi.
    """

    try:
        import service  # noqa: PLC0415 — ten moduł leży obok, dokładany do sys.path

        import yaml  # noqa: PLC0415 — opcjonalna zależność hosta

        raw = yaml.safe_load((service.hermes_home() / "config.yaml").read_text(encoding="utf-8")) or {}
        settings = (((raw.get("plugins") or {}).get("entries") or {}).get("ccp") or {}).get("settings") or {}
        return str(settings.get(name) or "").strip() if isinstance(settings, dict) else ""
    except Exception:  # brak configu, YAML albo importu: zostają domyślne
        return ""


def _number_setting(name: str, default: float) -> float:
    """Ustawienie liczbowe; wartość nieczytelna (``20s``) wraca do domyślnej.

    Literówka w configu nie może wywalić trasy 500 — użytkownik ma zobaczyć limity
    albo nazwany błąd, nie „brak połączenia z backendem".
    """

    raw = _setting(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default



def _reset_at(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_quota(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """``groups[].buckets[]`` → płaska lista okien, gotowa dla renderera.

    Rzuca ``QuotaError(code="format")``, gdy dokument nie ma oczekiwanego kształtu:
    lepiej pokazać „agy zmienił format" niż zero okien udające spokój.
    """

    if not isinstance(doc, dict):
        raise QuotaError("agy zwrócił coś innego niż JSON", code="format")
    status = str(doc.get("status") or "").upper()
    if status and status != "SUCCESS":
        raise QuotaError(f"agy zwrócił status {status}", code="status")

    data = (doc.get("command") or {}).get("data") or {}
    groups = data.get("groups")
    if not isinstance(groups, list) or not groups:
        raise QuotaError("odpowiedź /quota nie ma listy grup limitów", code="format")

    windows: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        name = str(group.get("name") or "Modele").strip()
        key = name.lower()
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            remaining = bucket.get("remaining_fraction")
            if not isinstance(remaining, (int, float)):
                continue
            windows.append({
                "group": GROUP_LABELS.get(key, name),
                "groupRaw": name,
                "window": str(bucket.get("window") or "").strip(),
                "remaining": max(0.0, min(1.0, float(remaining))),
                "resetAt": _reset_at(bucket.get("reset_time")),
                "detail": str(bucket.get("description") or "").strip() or None,
            })
    if not windows:
        raise QuotaError("żadne okno limitu nie miało remaining_fraction", code="format")
    return windows


def collect(*, runner: Callable[..., Any] = subprocess.run, timeout: float | None = None,
            now: Callable[[], float] = time.time) -> dict[str, Any]:
    """Jeden przebieg: uruchom ``agy``, sparsuj, zwróć payload dla trasy."""

    binary = command()
    limit = timeout if timeout is not None else _number_setting("antigravity_timeout_s", DEFAULT_TIMEOUT_S)
    started = now()
    try:
        proc = runner([binary, *QUOTA_ARGS], capture_output=True, text=True,
                      encoding="utf-8", errors="replace", timeout=limit)
    except FileNotFoundError as exc:
        raise QuotaError(f"nie znaleziono `{binary}` — zainstaluj Antigravity CLI", code="missing") from exc
    except subprocess.TimeoutExpired as exc:
        raise QuotaError(f"`{binary} -p=/quota` nie odpowiedział w {limit:.0f}s", code="timeout") from exc

    stdout = (proc.stdout or "").strip()
    if not stdout:
        raise QuotaError(f"`{binary} -p=/quota` nic nie zwrócił (kod {proc.returncode})", code="empty")
    try:
        doc = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise QuotaError(f"odpowiedź `{binary} -p=/quota` to nie JSON", code="format") from exc

    windows = parse_quota(doc)
    return {
        "signedIn": True,
        "windows": windows,
        "sampledAt": datetime.fromtimestamp(started, timezone.utc).isoformat(),
        "durationMs": round((now() - started) * 1000),
        "binary": binary,
    }


class QuotaCache:
    """Ten sam wzorzec co ``usage.UsageCache``: TTL + blokada, żeby dwa polle nie szły razem."""

    def __init__(self, ttl: float = CACHE_SECONDS, clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl = ttl
        self.clock = clock
        self._payload: dict[str, Any] | None = None
        self._error: QuotaError | None = None
        self._at: float | None = None
        self._lock = threading.Lock()

    def get(self, loader: Callable[[], dict[str, Any]]) -> tuple[dict[str, Any] | None, QuotaError | None, bool]:
        with self._lock:
            moment = self.clock()
            if self._at is not None and moment - self._at < self.ttl:
                return self._payload, self._error, True
            try:
                self._payload = loader()
                self._error = None
            except QuotaError as exc:
                self._payload, self._error = None, exc
            self._at = moment
            return self._payload, self._error, False

    def invalidate(self) -> None:
        with self._lock:
            self._at = None


_CACHE = QuotaCache()


def status_payload(*, refresh: bool = False) -> dict[str, Any]:
    """Payload trasy: ``ok``/``signedIn``/``windows``/``error`` + metadane sondy."""

    if refresh:
        _CACHE.invalidate()
    payload, error, cached = _CACHE.get(collect)
    if error is not None:
        return {
            "ok": False,
            "signedIn": error.code != "missing",
            "sessionKnown": error.code != "missing",
            "windows": [],
            "error": str(error),
            "errorCode": error.code,
            "cached": cached,
            "pollMs": poll_ms(),
        }
    return {"ok": True, "error": None, "cached": cached, "pollMs": poll_ms(), "sessionKnown": True, **(payload or {})}
