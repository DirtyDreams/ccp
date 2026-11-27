"""Stan i sterowanie usługą ``ccp.service`` (lokalne proxy Command Code).

Ten moduł jest jedynym miejscem, w którym mieszka logika: wyprowadzanie stanu
z wyjść ``systemctl`` (``status_payload`` — czysta funkcja), cienkie uruchamiacze
poleceń (``systemctl_show`` / ``read_journal`` / ``probe_port``) oraz akcje
(``start``/``stop``/``restart``). ``plugin_api.py`` tłumaczy wyniki na HTTP,
a testy podają fałszywe wyjścia ``systemctl`` — bez żywego systemd.

Kontrakt stanu (``GET /api/plugins/ccp/status``)::

    running      unit active + port przyjmuje połączenie
    stopped      unit inactive/dead i port zamknięty
    starting     unit activating/start-pre
    stopping     unit deactivating
    error        failed, albo unit active a port zamknięty
    unavailable  brak systemctl, brak unitu, albo systemctl nie odpowiedział

Kluczowa decyzja: port jest próbkowany TCP, bez tokenu. ``/healthz`` bez tokenu
zwraca 401, więc token nigdy nie jest potrzebny, żeby powiedzieć „serwer żyje”.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

import usage

UNIT_DEFAULT = "ccp.service"
PORT_DEFAULT = 8099
HOST_DEFAULT = "127.0.0.1"

#: Pola, których potrzebuje kontrakt statusu. Monotoniczny znacznik startu jest
#: tu zamiast czytelnej daty, bo ta jest zależna od locale i strefy.
SHOW_PROPERTIES = (
    "ActiveState",
    "SubState",
    "MainPID",
    "Result",
    "UnitFileState",
    "LoadState",
    "ActiveEnterTimestampMonotonic",
    "NRestarts",
)

#: Stany jednostki, które znaczą „jeszcze nie ma czego pokazać”.
_TRANSITIONAL = {"activating": "starting", "reloading": "starting", "deactivating": "stopping"}
_STOPPED_STATES = {"inactive", "dead"}


class Busy(RuntimeError):
    """Inna akcja trzyma blokadę — wołający odpowiada 409."""


class ActionFailed(RuntimeError):
    """``systemctl`` odmówił; ``status`` w odpowiedzi niesie stan po próbie."""


@dataclass(frozen=True)
class Settings:
    unit: str = UNIT_DEFAULT
    port: int = PORT_DEFAULT
    host: str = HOST_DEFAULT
    repo_dir: str = ""


# --------------------------------------------------------------------------- #
# Ustawienia
# --------------------------------------------------------------------------- #


def hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))


def load_settings() -> Settings:
    """Ustawienia z ``plugins.entries.ccp.settings`` w ``config.yaml``.

    Brak pliku, brak PyYAML albo brak wpisu to nie błąd — zostają wartości
    domyślne, więc wtyczka działa też przed pierwszym ``install.sh``.
    """

    unit, port, repo_dir = UNIT_DEFAULT, PORT_DEFAULT, ""
    path = hermes_home() / "config.yaml"
    try:
        import yaml  # noqa: PLC0415 — opcjonalna zależność hosta

        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        entries = ((raw.get("plugins") or {}).get("entries") or {})
        settings = ((entries.get("ccp") or {}).get("settings") or {})
        if isinstance(settings, dict):
            unit = str(settings.get("unit") or unit)
            repo_dir = str(settings.get("repo_dir") or repo_dir)
            if settings.get("port") is not None:
                port = int(settings["port"])
    except (OSError, ImportError, ValueError, TypeError):
        pass
    return Settings(unit=unit, port=port, repo_dir=repo_dir)


# --------------------------------------------------------------------------- #
# Cienkie uruchamiacze poleceń
# --------------------------------------------------------------------------- #


def run_command(args: Iterable[str], timeout: float = 15.0) -> tuple[bool, str, str]:
    """Uruchom polecenie bez powłoki; ``(ok, stdout, stderr)``, nigdy wyjątek."""

    try:
        proc = subprocess.run(
            list(args),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return False, "", "nie znaleziono polecenia"
    except subprocess.TimeoutExpired:
        return False, "", f"polecenie przekroczyło {timeout:g} s"
    except OSError as exc:  # pragma: no cover — środowisko bez /proc, rzadkie
        return False, "", str(exc)
    ok = proc.returncode == 0
    return ok, proc.stdout or "", proc.stderr or ""


def systemctl_show(unit: str) -> str | None:
    """Surowy ``systemctl --user show`` albo ``None``, gdy unit nie istnieje."""

    if shutil.which("systemctl") is None:
        return None
    # Krótki timeout: `/status` jest na ścieżce pollu co 10 s, a zawieszony
    # systemd użytkownika nie może zamrozić okna na 15 s.
    ok, out, _err = run_command(
        ["systemctl", "--user", "show", unit, "-p", ",".join(SHOW_PROPERTIES)], timeout=5.0
    )
    if not ok or not out.strip():
        return None
    return out


def read_journal(unit: str, lines: int = 8) -> str:
    if shutil.which("journalctl") is None:
        return ""
    ok, out, _err = run_command(
        ["journalctl", "--user", "-u", unit, "-n", str(lines), "--no-pager", "-o", "cat"],
        timeout=2.0,
    )
    return out if ok else ""


def probe_port(port: int, host: str = HOST_DEFAULT, timeout: float = 0.5) -> bool:
    """Czy na ``host:port`` ktoś przyjmuje połączenie TCP (token niepotrzebny)."""

    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def _now_monotonic() -> float:
    """Sekundy od uruchomienia systemu — ta sama podstawa co timestampy systemd."""

    try:
        return float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        return time.monotonic()


# --------------------------------------------------------------------------- #
# Czyste wyprowadzanie stanu
# --------------------------------------------------------------------------- #


def parse_show(text: str) -> dict[str, Any]:
    """``Key=Value`` z ``systemctl show`` → słownik z typami, jakie potrzebuje UI."""

    props: dict[str, str] = {}
    for line in (text or "").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            props[key.strip()] = value.strip()

    def as_int(key: str) -> int | None:
        raw = props.get(key) or ""
        try:
            number = int(raw)
        except ValueError:
            return None
        return number or None

    active = props.get("ActiveState") or ""
    return {
        "active": active or None,
        "sub": props.get("SubState") or None,
        "load": props.get("LoadState") or None,
        "pid": as_int("MainPID"),
        "result": props.get("Result") or None,
        "enabled": (props.get("UnitFileState") or "") in {"enabled", "enabled-runtime"},
        "active_enter_monotonic": as_int("ActiveEnterTimestampMonotonic"),
        "restarts": as_int("NRestarts") or 0,
    }


def uptime_seconds(active_enter_monotonic: int | None, now_monotonic: float | None = None) -> int | None:
    if not active_enter_monotonic or active_enter_monotonic <= 0:
        return None
    now = _now_monotonic() if now_monotonic is None else now_monotonic
    delta = now - (active_enter_monotonic / 1_000_000.0)
    return int(delta) if delta >= 0 else None


def _last_meaningful_line(journal: str) -> str:
    for line in reversed((journal or "").splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def derive_state(
    info: dict[str, Any] | None,
    port_listening: bool,
    port: int = PORT_DEFAULT,
    unit: str = "",
) -> tuple[str, str | None]:
    """(stan, ``last_error``) z pól jednostki i próbki portu. Bez efektów ubocznych."""

    if not info or not info.get("active"):
        return "unavailable", "systemctl nie zwrócił stanu unitu"

    # `systemctl show` odpowiada kodem 0 także dla unitu, którego nie ma:
    # LoadState=not-found, ActiveState=inactive. Bez tego rozróżnienia brak
    # unitu wyglądał jak „zatrzymane” i klik Start nie miał czego uruchomić.
    load = info.get("load")
    name = unit or "unit"
    if load == "not-found":
        return "unavailable", f"nie ma unitu {name} w systemd użytkownika"
    if load == "masked":
        return "unavailable", f"unit {name} jest zamaskowany (LoadState=masked) — start niemożliwy"
    if load in {"error", "bad-setting"}:
        return "unavailable", f"unit {name} nie załadował się (LoadState={load})"

    active = info["active"]
    sub = info.get("sub") or ""
    result = info.get("result")

    if active in _TRANSITIONAL:
        return _TRANSITIONAL[active], None

    if active == "failed":
        reason = f"unit failed (Result={result or 'brak'})"
        return "error", reason

    if active == "active":
        if port_listening:
            return "running", None
        if sub in {"start-pre", "start"}:
            return "starting", None
        pid = info.get("pid")
        owner = f"proces PID {pid}" if pid else "proces"
        return "error", f"{owner} działa, ale port {HOST_DEFAULT}:{port} nie odpowiada"

    if active in _STOPPED_STATES:
        if port_listening:
            # Port żyje, unit stoi — proxy uruchomione ręcznie, poza usługą.
            return "running", None
        if result and result != "success":
            return "error", f"unit zakończony z Result={result}"
        return "stopped", None

    return "error", f"nieznany stan unitu: {active}"


def actions_for(state: str) -> list[str]:
    if state == "running":
        return ["stop", "restart"]
    if state == "stopped":
        return ["start"]
    if state == "error":
        return ["start", "restart"]
    return []


def status_payload(
    settings: Settings,
    *,
    info: dict[str, Any] | None,
    port_listening: bool,
    journal: str = "",
    checked_at: datetime | None = None,
    now_monotonic: float | None = None,
    unavailable_reason: str | None = None,
) -> dict[str, Any]:
    state, last_error = (
        ("unavailable", unavailable_reason)
        if unavailable_reason
        else derive_state(info, port_listening, settings.port, settings.unit)
    )
    info = info or {}

    if state == "error" and not unavailable_reason:
        tail = _last_meaningful_line(journal)
        if tail and tail not in (last_error or ""):
            last_error = f"{last_error} · ostatni log: {tail}"
        # `Restart=on-failure` podnosi NRestarts bez udziału człowieka. Rosnący
        # licznik to pętla, nie „działa” — mówimy to wprost, zamiast milczeć.
        restarts = int(info.get("restarts") or 0)
        if restarts:
            loop = f"restarty: {restarts} — usługa wpada w pętlę (Restart=on-failure)"
            last_error = f"{last_error} · {loop}" if last_error else loop

    if state == "running" and info.get("active") in _STOPPED_STATES:
        last_error = None  # celowo czysto: „działa poza usługą” to nie błąd

    stamp = checked_at or datetime.now().astimezone()
    return {
        "state": state,
        "unit": settings.unit,
        "port": settings.port,
        "pid": info.get("pid") if state != "unavailable" else None,
        "uptime_seconds": uptime_seconds(info.get("active_enter_monotonic"), now_monotonic),
        "port_listening": bool(port_listening),
        "unit_state": info.get("active"),
        "unit_substate": info.get("sub"),
        "unit_result": info.get("result"),
        "restarts": info.get("restarts", 0),
        "enabled": bool(info.get("enabled")),
        "last_error": last_error,
        "checked_at": stamp.isoformat(timespec="seconds"),
        "actions": actions_for(state),
        "repo_dir": settings.repo_dir or None,
        "ui": beat_summary(stamp),
    }


def collect_status(settings: Settings | None = None) -> dict[str, Any]:
    """Żywy odczyt: jedno ``systemctl show``, jedna próbka portu, journal gdy błąd."""

    settings = settings or load_settings()

    if shutil.which("systemctl") is None:
        return status_payload(
            settings,
            info=None,
            port_listening=False,
            unavailable_reason="brak systemctl w PATH",
        )

    show = systemctl_show(settings.unit)
    if show is None:
        return status_payload(
            settings,
            info=None,
            port_listening=False,
            unavailable_reason=f"nie ma unitu {settings.unit} w systemd użytkownika",
        )

    info = parse_show(show)
    listening = probe_port(settings.port, settings.host)
    state, _ = derive_state(info, listening, settings.port, settings.unit)
    journal = read_journal(settings.unit) if state == "error" else ""
    return status_payload(settings, info=info, port_listening=listening, journal=journal)


# --------------------------------------------------------------------------- #
# Akcje
# --------------------------------------------------------------------------- #

_ACTION_LOCK = threading.Lock()


@contextmanager
def _exclusive():
    if not _ACTION_LOCK.acquire(blocking=False):
        raise Busy("inna akcja ccp jest w toku")
    try:
        yield
    finally:
        _ACTION_LOCK.release()


def _wait_for(
    settings: Settings,
    predicate: Callable[[dict[str, Any]], bool],
    wait_seconds: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> dict[str, Any]:
    deadline = clock() + wait_seconds
    while True:
        status = collect_status(settings)
        if predicate(status) or clock() >= deadline:
            return status
        sleep(min(0.25, max(0.0, deadline - clock())))


def _start_locked(
    settings: Settings,
    wait_seconds: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> dict[str, Any]:
    ok, _out, err = run_command(["systemctl", "--user", "start", settings.unit])
    if not ok:
        status = collect_status(settings)
        if status.get("state") != "unavailable":
            status["state"] = "error"
            status["actions"] = actions_for("error")
        # Powód z systemctl ma pierwszeństwo; komunikat z derive_state zostaje,
        # gdy stderr jest pusty (np. unit nie istnieje).
        status["last_error"] = (
            _last_meaningful_line(err) or status.get("last_error") or "systemctl start nie powiódł się"
        )
        return {"ok": False, "status": status}

    status = _wait_for(settings, lambda st: st["state"] == "running", wait_seconds, sleep, clock)
    if status["state"] == "running":
        return {"ok": True, "status": status}

    state = status.get("state")
    if state in {"starting", "stopped"}:
        # Nie otworzyło portu w oknie czasowym: meldujemy błąd i akcje ratunkowe,
        # zamiast oddawać „stopped”/„starting”, co wygląda jak brak reakcji na klik.
        status["state"] = "error"
        status["actions"] = actions_for("error")
        status["last_error"] = f"nie wystartowało w {wait_seconds:g} s — sprawdź log"
    else:
        # `error` z derive_state już niesie powód (np. proces żyje, port nie odpowiada).
        status["last_error"] = status.get("last_error") or (
            f"nie wystartowało w {wait_seconds:g} s — sprawdź log"
        )
    return {"ok": False, "status": status}


def _stop_locked(
    settings: Settings,
    wait_seconds: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> dict[str, Any]:
    ok, _out, err = run_command(["systemctl", "--user", "stop", settings.unit])
    if not ok:
        status = collect_status(settings)
        if status.get("state") != "unavailable":
            status["state"] = "error"
            status["actions"] = actions_for("error")
        status["last_error"] = (
            _last_meaningful_line(err) or status.get("last_error") or "systemctl stop nie powiódł się"
        )
        return {"ok": False, "status": status}

    def stopped(status: dict[str, Any]) -> bool:
        return status["state"] == "stopped" and not status["port_listening"]

    status = _wait_for(settings, stopped, wait_seconds, sleep, clock)
    if stopped(status):
        return {"ok": True, "status": status}

    state = status.get("state")
    if state == "stopping":
        # Przejście wisi — meldujemy błąd i akcje ratunkowe, nie „zaraz się zatrzyma”.
        status["state"] = "error"
        status["actions"] = actions_for("error")
        status["last_error"] = f"nie zatrzymało się w {wait_seconds:g} s — sprawdź log"
    elif state == "running" and status.get("port_listening"):
        # Port żyje dalej: proxy uruchomione ręcznie, poza jednostką. Nie kłamiemy.
        status["last_error"] = (
            f"usługa zatrzymana, ale port {settings.port} nadal otwarty — proxy działa poza usługą"
        )
    else:
        status["last_error"] = status.get("last_error") or "usługa nie potwierdziła zatrzymania"
    return {"ok": False, "status": status}


def start(
    settings: Settings | None = None,
    *,
    wait_seconds: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    settings = settings or load_settings()
    with _exclusive():
        return _start_locked(settings, wait_seconds, sleep, clock)


def stop(
    settings: Settings | None = None,
    *,
    wait_seconds: float = 10.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    settings = settings or load_settings()
    with _exclusive():
        return _stop_locked(settings, wait_seconds, sleep, clock)


def restart(
    settings: Settings | None = None,
    *,
    stop_seconds: float = 10.0,
    start_seconds: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    settings = settings or load_settings()
    with _exclusive():
        stopped = _stop_locked(settings, stop_seconds, sleep, clock)  # nieudany stop nie blokuje startu
        started = _start_locked(settings, start_seconds, sleep, clock)
        if not started["ok"] and not stopped["ok"]:
            # Restart ma dwa ogniwa. Gdy zawiodą oba, panel musi pokazać oba
            # powody — inaczej widać tylko ogon startu i nie wiadomo, co się stało.
            stop_reason = stopped["status"].get("last_error")
            start_reason = started["status"].get("last_error") or "start nie powiódł się"
            if stop_reason and stop_reason not in start_reason:
                started["status"]["last_error"] = f"stop: {stop_reason} · start: {start_reason}"
        return started


# --------------------------------------------------------------------------- #
# Heartbeat z paska (dowód, że kontrolka naprawdę się renderuje)
# --------------------------------------------------------------------------- #


def beat_path() -> Path:
    override = os.environ.get("CCP_BEAT_FILE")
    if override:
        return Path(override)
    return hermes_home() / "plugins" / "ccp" / ".state" / "beat.json"


def write_beat(state: str, *, at: datetime | None = None) -> dict[str, Any]:
    stamp = at or datetime.now().astimezone()
    record = {"state": str(state or "unknown")[:32], "at": stamp.isoformat(timespec="seconds")}
    path = beat_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass  # brak zapisu nie może wywrócić paska
    return record


def read_beat() -> dict[str, Any] | None:
    try:
        data = json.loads(beat_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def beat_summary(now: datetime | None = None) -> dict[str, Any]:
    record = read_beat()
    if not record:
        return {"last_beat_at": None, "last_beat_state": None, "seconds_since_beat": None}
    seconds: int | None = None
    try:
        beat_at = datetime.fromisoformat(str(record.get("at")))
        seconds = max(0, int(((now or datetime.now().astimezone()) - beat_at).total_seconds()))
    except (TypeError, ValueError):
        pass
    return {
        "last_beat_at": record.get("at"),
        "last_beat_state": record.get("state"),
        "seconds_since_beat": seconds,
    }


def settings_with(settings: Settings | None = None, **changes: Any) -> Settings:
    """Wygodne nadpisanie ustawień w testach i w install.sh."""

    return replace(settings or load_settings(), **changes)


# --------------------------------------------------------------------------- #
# Limity i prędkość (T2) — składane na wierzchu stanu usługi
# --------------------------------------------------------------------------- #

#: Poll chipa to 10 s; billing nie może być pytany częściej niż co 30 s.
_USAGE_CACHE = usage.UsageCache()


def invalidate_usage(usage_cache: Any | None = None) -> None:
    """Wyczyść cache limitów — po zmianie konta stare liczby są już nieprawdziwe."""

    (usage_cache or _USAGE_CACHE).invalidate()


def speed_snapshot(
    settings: Settings,
    *,
    latency_probe: Callable[[str, int], int | None] = usage.probe_latency,
    log_reader: Callable[[], list[str]] = usage.read_log_tail,
    sample: int = usage.SPEED_SAMPLE,
) -> dict[str, Any]:
    """Opóźnienie sondy i przepływność ostatnich tur — bez udawania danych.

    Sonda idzie pierwsza: jest tania i lokalna. Log może nie istnieć (świeża
    instalacja) albo nie mieć jeszcze pól tokenów (log sprzed pomiaru) — wtedy
    ``tokens_per_second`` jest ``None``.
    """

    speed = usage.speed_from_log(log_reader(), sample)
    speed["latency_ms"] = latency_probe(settings.host, settings.port)
    return speed


def _limit_warnings(
    status: dict[str, Any],
    limits: dict[str, Any] | None,
    limits_error: str | None,
) -> list[dict[str, str]]:
    warns = usage.warnings_for(limits, limits_error)
    # Pętla restartów to problem usługi, nie billingu — dopisujemy ją tutaj,
    # bo `last_error` widzi tylko stan `error`.
    restarts = int(status.get("restarts") or 0)
    if status.get("state") == "running" and restarts >= 3:
        warns.append({"kind": "warn", "message": f"usługa restartowała się {restarts}× — możliwa pętla"})
    return warns


def collect_full_status(
    settings: Settings | None = None,
    *,
    usage_cache: Any | None = None,
    latency_probe: Callable[[str, int], int | None] = usage.probe_latency,
    log_reader: Callable[[], list[str]] = usage.read_log_tail,
) -> dict[str, Any]:
    """``collect_status`` + limity + prędkość + ostrzeżenia.

    Osobna funkcja, a nie rozszerzenie ``collect_status``: stan usługi ma
    pozostawać tani i testowalny bez sieci, a billing bywa wolny (do 4 s).
    """

    settings = settings or load_settings()
    status = collect_status(settings)
    cache = usage_cache or _USAGE_CACHE
    payload, limits_error, from_cache = cache.get(lambda: usage.fetch_usage(settings))
    limits = usage.summary_limits(payload)

    status["limits"] = limits
    status["limits_error"] = limits_error
    status["limits_cached"] = bool(from_cache)
    status["speed"] = speed_snapshot(
        settings,
        latency_probe=latency_probe,
        log_reader=log_reader,
    )
    status["warnings"] = _limit_warnings(status, limits, limits_error)
    return status
