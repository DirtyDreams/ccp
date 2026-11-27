"""Limity, zużycie i prędkość dla okna DirtyProxy.

Trzy źródła, każde z własnym trybem awarii:

* ``/v1/usage`` lokalnego proxy → kredyty, okna 5 h i tygodniowe, subskrypcja.
  Wymaga tokenu klienckiego proxy; czytamy go tutaj, w backendzie, żeby nigdy
  nie trafił do renderera.
* log JSONL proxy (``CCP_LOG_PATH``) → tokeny/s i TTFT ostatnich tur. Linie
  sprzed wdrożenia pomiaru nie mają tych pól, więc brak danych to ``None``,
  nigdy zero.
* próbka TCP na porcie proxy → opóźnienie połączenia w ms.

Wszystkie funkcje liczące są czyste: przyjmują dane, zwracają słownik. IO jest
wydzielone do ``fetch_usage`` / ``probe_latency`` / ``read_log_tail``, żeby testy
nie potrzebowały żywej usługi.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

DEFAULT_LOG_PATH = Path.home() / ".local" / "state" / "ccp" / "ccp.log"
USAGE_CACHE_SECONDS = 30.0
SPEED_SAMPLE = 20


# --------------------------------------------------------------------------- #
# Token kliencki proxy (tylko po stronie backendu)
# --------------------------------------------------------------------------- #


def client_token_path() -> Path:
    return Path(os.environ.get("CCP_TOKEN_PATH") or (Path.home() / ".config" / "ccp" / "client.token"))


def read_client_token(env: dict[str, str] | None = None) -> str | None:
    """Token kliencki z ``CCP_TOKEN`` albo pliku 0600; ``None``, gdy go nie ma."""

    env = env if env is not None else dict(os.environ)
    from_env = (env.get("CCP_TOKEN") or "").strip()
    if from_env:
        return from_env
    try:
        token = client_token_path().read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


# --------------------------------------------------------------------------- #
# Limity z /v1/usage
# --------------------------------------------------------------------------- #


def _percent(used: Any, cap: Any) -> float | None:
    try:
        used_f = float(used)
        cap_f = float(cap)
    except (TypeError, ValueError):
        return None
    if cap_f <= 0 or used_f < 0:
        return None
    return round(min(100.0, (used_f / cap_f) * 100.0), 1)


def _iso_from_ms(value: Any) -> str | None:
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def _window(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    used = raw.get("used")
    cap = raw.get("cap")
    out = {
        "used": used if isinstance(used, (int, float)) else None,
        "cap": cap if isinstance(cap, (int, float)) else None,
        "percent": _percent(used, cap),
        "reset_at": _iso_from_ms(raw.get("resetAt")),
        "exceeded": raw.get("exceeded") is True,
    }
    if out["used"] is None and out["cap"] is None:
        return None
    return out


def summary_limits(payload: Any) -> dict[str, Any] | None:
    """Surowa odpowiedź ``/v1/usage`` → kontrakt sekcji „Limity”.

    ``None`` znaczy „upstream nic nie powiedział” — okno ma wtedy pokazać
    „niedostępne”, a nie zera, które wyglądają jak pełny limit.
    """

    if not isinstance(payload, dict):
        return None
    credits_root = payload.get("credits") if isinstance(payload.get("credits"), dict) else {}
    credits = credits_root.get("credits") if isinstance(credits_root.get("credits"), dict) else {}
    windows = credits_root.get("windowLimits") if isinstance(credits_root.get("windowLimits"), dict) else {}

    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    subscription_raw = payload.get("subscription") if isinstance(payload.get("subscription"), dict) else {}
    subscription = subscription_raw.get("data") if isinstance(subscription_raw.get("data"), dict) else {}

    monthly = credits.get("monthlyCredits")
    purchased = credits.get("purchasedCredits")
    free = credits.get("freeCredits")

    def as_number(value: Any) -> float | None:
        return float(value) if isinstance(value, (int, float)) else None

    monthly_f = as_number(monthly)
    purchased_f = as_number(purchased) or 0.0
    free_f = as_number(free) or 0.0
    remaining = round(monthly_f + purchased_f + free_f, 6) if monthly_f is not None else None

    result: dict[str, Any] = {
        "five_hour": _window(windows.get("fiveHour")),
        "weekly": _window(windows.get("weekly")),
        "credits": {
            "monthly": monthly_f,
            "purchased": purchased_f,
            "free": free_f,
            "remaining": remaining,
            "below_threshold": credits.get("belowThreshold") is True,
        },
        "plan": {
            "id": subscription.get("planId"),
            "status": subscription.get("status"),
            "period_end": subscription.get("currentPeriodEnd"),
            "cancel_at_period_end": subscription.get("cancelAtPeriodEnd") is True,
        },
        "tokens": {
            "in": usage.get("totalTokensIn") if isinstance(usage.get("totalTokensIn"), (int, float)) else None,
            "out": usage.get("totalTokensOut") if isinstance(usage.get("totalTokensOut"), (int, float)) else None,
            "requests": usage.get("totalCount") if isinstance(usage.get("totalCount"), (int, float)) else None,
        },
    }

    if (
        result["five_hour"] is None
        and result["weekly"] is None
        and result["credits"]["remaining"] is None
        and result["plan"]["id"] is None
    ):
        return None
    return result


def warnings_for(
    limits: dict[str, Any] | None,
    limits_error: str | None,
    *,
    threshold: float = 80.0,
) -> list[dict[str, str]]:
    """Ostrzeżenia, które mają sens bez zaglądania w UI.

    Błąd pobrania limitów to ostrzeżenie, nie błąd proxy: proxy może działać
    doskonale, gdy billing milczy.
    """

    out: list[dict[str, str]] = []
    if limits_error and limits is None:
        out.append({"kind": "warn", "message": f"limity niedostępne: {limits_error}"})
        return out
    if not limits:
        return out

    for key, label in (("five_hour", "okno 5 h"), ("weekly", "okno tygodniowe")):
        window = limits.get(key)
        if not window:
            continue
        if window.get("exceeded"):
            out.append({"kind": "error", "message": f"{label}: limit wyczerpany"})
        elif isinstance(window.get("percent"), (int, float)) and window["percent"] >= threshold:
            out.append({"kind": "warn", "message": f"{label}: {window['percent']:.0f}% limitu"})

    credits = limits.get("credits") or {}
    remaining = credits.get("remaining")
    if isinstance(remaining, (int, float)) and remaining <= 0:
        out.append({"kind": "error", "message": "kredyty wyczerpane — usługa odmówi generowania"})
    elif isinstance(remaining, (int, float)) and credits.get("below_threshold"):
        out.append({"kind": "warn", "message": "kredyty poniżej progu"})

    plan = limits.get("plan") or {}
    if plan.get("cancel_at_period_end"):
        out.append({"kind": "warn", "message": "subskrypcja kończy się z końcem okresu"})
    return out


# --------------------------------------------------------------------------- #
# Prędkość
# --------------------------------------------------------------------------- #


def _line_record(line: str) -> dict[str, Any] | None:
    try:
        record = json.loads(line)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def speed_from_log(lines: list[str], sample: int = SPEED_SAMPLE) -> dict[str, Any]:
    """Tokeny/s, TTFT i czas ostatniej tury z ogona logu proxy.

    Bierzemy tylko ukończone tury czatu z policzonymi tokenami. Tura bez
    ``tokens_out`` (np. log sprzed wdrożenia pomiaru) nie wchodzi do średniej,
    ale jej brak nie zeruje sekcji — po prostu nie ma danych.
    """

    turns: list[dict[str, Any]] = []
    for line in lines[-400:]:
        record = _line_record(line)
        if not record or record.get("path") != "/v1/chat/completions":
            continue
        if record.get("outcome") != "finish":
            continue
        tokens_out = record.get("tokens_out")
        total_ms = record.get("ms")
        if not isinstance(tokens_out, (int, float)) or tokens_out <= 0:
            continue
        if not isinstance(total_ms, (int, float)) or total_ms <= 0:
            continue
        ttft = record.get("ttft_ms") if isinstance(record.get("ttft_ms"), (int, float)) else None
        generation_ms = total_ms - ttft if ttft is not None else total_ms
        if generation_ms <= 0:
            continue
        turns.append(
            {
                "at": record.get("ts"),
                "status": record.get("status"),
                "tokens_in": record.get("tokens_in"),
                "tokens_out": tokens_out,
                "ttft_ms": ttft,
                "ms": total_ms,
                "tokens_per_second": round(tokens_out / (generation_ms / 1000.0), 1),
            }
        )

    recent = turns[-sample:]
    if not recent:
        return {
            "tokens_per_second": None,
            "ttft_ms": None,
            "tokens_out": None,
            "last_turn_at": None,
            "samples": 0,
            "history": [],
        }

    last = recent[-1]
    rates = [turn["tokens_per_second"] for turn in recent]
    rates.sort()
    median = rates[len(rates) // 2] if len(rates) % 2 else round((rates[len(rates) // 2 - 1] + rates[len(rates) // 2]) / 2, 1)
    return {
        "tokens_per_second": median,
        "last_tokens_per_second": last["tokens_per_second"],
        "ttft_ms": last["ttft_ms"],
        "tokens_out": last["tokens_out"],
        "last_turn_at": last["at"],
        "samples": len(recent),
        "history": [
            {"at": turn["at"], "tokens_per_second": turn["tokens_per_second"], "ttft_ms": turn["ttft_ms"]}
            for turn in recent[-10:]
        ],
    }


def log_path() -> Path:
    override = os.environ.get("CCP_LOG_PATH")
    return Path(override) if override else DEFAULT_LOG_PATH


def read_log_tail(path: Path | None = None, lines: int = 400, max_bytes: int = 256 * 1024) -> list[str]:
    """Ostatnie ``lines`` linii logu, czytane od końca pliku.

    Log rośnie bez rotacji, więc wczytanie całego pliku przy każdym pollu
    (co 10 s) byłoby kosztem rosnącym z wiekiem instalacji. Czytamy ogon
    blokami i odrzucamy pierwszą, urwaną linię.
    """

    target = path or log_path()
    try:
        with target.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            block = min(max_bytes, size)
            handle.seek(size - block)
            data = handle.read(block)
    except OSError:
        return []
    text = data.decode("utf-8", "replace")
    if block < size and "\n" in text:
        text = text.split("\n", 1)[1]
    return text.splitlines()[-lines:]


def probe_latency(host: str, port: int, timeout: float = 0.5) -> int | None:
    """Czas otwarcia połączenia TCP w ms — „prędkość połączenia” bez tokenu."""

    started = time.perf_counter()
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            pass
    except (OSError, ValueError):
        return None
    return max(0, int(round((time.perf_counter() - started) * 1000)))


# --------------------------------------------------------------------------- #
# IO do proxy
# --------------------------------------------------------------------------- #


class UsageUnavailable(RuntimeError):
    """``/v1/usage`` nie odpowiedziało sensownie; komunikat jest bezpieczny."""


def fetch_usage(
    settings: Any,
    *,
    timeout: float = 4.0,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """``GET /v1/usage`` lokalnego proxy z tokenem klienckim (bez sekretu w błędzie)."""

    token = read_client_token()
    if not token:
        raise UsageUnavailable("brak tokenu klienckiego proxy (~/.config/ccp/client.token)")
    host = getattr(settings, "host", "127.0.0.1") or "127.0.0.1"
    port = int(getattr(settings, "port", 8099))
    request = urllib.request.Request(
        f"http://{host}:{port}/v1/usage",
        headers={"Authorization": f"Bearer {token}", "accept": "application/json"},
    )
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(request, timeout=timeout) as response:  # type: ignore[union-attr]
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:  # type: ignore[attr-defined]
        raise UsageUnavailable(f"proxy odpowiedziało {exc.code}") from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:  # type: ignore[attr-defined]
        raise UsageUnavailable("proxy nie odpowiada na /v1/usage") from exc
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise UsageUnavailable("odpowiedź /v1/usage nie jest JSON-em") from exc
    if not isinstance(payload, dict):
        raise UsageUnavailable("odpowiedź /v1/usage ma nieznany kształt")
    return payload


class UsageCache:
    """Krótka pamięć limitów: poll co 10 s nie może zamęczać billingu."""

    def __init__(self, ttl: float = USAGE_CACHE_SECONDS, clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl = ttl
        self.clock = clock
        self._payload: dict[str, Any] | None = None
        self._error: str | None = None
        self._at: float | None = None
        # `/status` jest synchroniczny, więc FastAPI woła go z threadpoola:
        # bez blokady dwa polle po wygaśnięciu TTL idą do billingu równolegle
        # i mogą nadpisać świeży wynik starszym błędem.
        self._lock = threading.Lock()

    def get(self, loader: Callable[[], dict[str, Any]]) -> tuple[dict[str, Any] | None, str | None, bool]:
        """``(payload, error, from_cache)``; wyjątek loadera staje się komunikatem."""

        with self._lock:
            now = self.clock()
            if self._at is not None and now - self._at < self.ttl:
                return self._payload, self._error, True
            try:
                self._payload = loader()
                self._error = None
            except UsageUnavailable as exc:
                self._payload = None
                self._error = str(exc)
            self._at = self.clock()
            return self._payload, self._error, False

    def invalidate(self) -> None:
        with self._lock:
            self._at = None
