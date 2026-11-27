"""Konta Command Code: magazyn, walidacja klucza i przełączanie aktywnego konta.

Dwie warstwy trwałości:

* ``accounts.json`` (0600) — nasz magazyn wielu kont, z kluczem każdego z nich.
* ``~/.commandcode/auth.json`` (0600) — plik, który czyta CLI ``cmdc`` i proxy;
  zapisujemy go przy przełączeniu, żeby cały ekosystem widział to samo konto.

Klucz nigdy nie opuszcza backendu: ``public_view`` go nie zwraca, komunikaty
błędów go nie zawierają, a testy sprawdzają to wprost. Walidacja idzie do
``/alpha/whoami`` — tego samego miejsca, którego używa CLI przy logowaniu.
"""

from __future__ import annotations

import hmac
import html
import json
import os
import secrets
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlparse

API_BASE_DEFAULT = "https://api.commandcode.ai"
AUTH_FILE_DEFAULT = Path.home() / ".commandcode" / "auth.json"
ACCOUNTS_VERSION = 1


class AccountError(RuntimeError):
    """Błąd konta z kodem HTTP, który warstwa API poda dalej jako 4xx."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))


def accounts_path() -> Path:
    override = os.environ.get("CCP_ACCOUNTS_PATH")
    return Path(override) if override else hermes_home() / "plugins" / "ccp" / "accounts.json"


def auth_path() -> Path:
    override = os.environ.get("CMDC_AUTH_PATH")
    return Path(override) if override else AUTH_FILE_DEFAULT


def api_base() -> str:
    return (os.environ.get("CCP_API_BASE") or API_BASE_DEFAULT).rstrip("/")


def _atomic_write(path: Path, payload: dict[str, Any], mode: int = 0o600) -> None:
    """Zapis przez plik tymczasowy w tym samym katalogu + ``os.replace``."""

    data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    _atomic_write_bytes(path, data, mode)


def _atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Ta sama atomowość dla surowych bajtów — używa jej przywracanie auth.json."""

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = tempfile.NamedTemporaryFile("wb", dir=str(path.parent), prefix=f".{path.name}.", delete=False)
    temp_name = handle.name
    try:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    except BaseException:
        # Nie zostawiamy śmieci z kluczem w katalogu, gdy zapis padnie.
        try:
            handle.close()
        finally:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
        raise


# --------------------------------------------------------------------------- #
# Magazyn kont
# --------------------------------------------------------------------------- #


def empty_store() -> dict[str, Any]:
    return {"version": ACCOUNTS_VERSION, "active": None, "accounts": []}


def load_store(path: Path | None = None) -> dict[str, Any]:
    """Magazyn z dysku; brak pliku lub śmieci w nim to pusty magazyn, nie błąd."""

    target = path or accounts_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty_store()
    if not isinstance(raw, dict) or not isinstance(raw.get("accounts"), list):
        return empty_store()
    accounts = [item for item in raw["accounts"] if isinstance(item, dict) and item.get("userId")]
    return {
        "version": ACCOUNTS_VERSION,
        "active": raw.get("active") if isinstance(raw.get("active"), str) else None,
        "accounts": accounts,
    }


def save_store(store: dict[str, Any], path: Path | None = None) -> None:
    _atomic_write(path or accounts_path(), store)


def account_record(
    user: dict[str, Any],
    api_key: str,
    *,
    key_name: str = "ccp-panel",
    authenticated_at: datetime | None = None,
) -> dict[str, Any]:
    """Rekord z odpowiedzi ``/alpha/whoami`` + klucz (klucz zostaje w środku)."""

    user_id = str(user.get("id") or "").strip()
    if not user_id:
        raise AccountError("odpowiedź /alpha/whoami nie zawiera id użytkownika", 502)
    stamp = (authenticated_at or datetime.now().astimezone()).isoformat(timespec="seconds")
    return {
        "userId": user_id,
        "userName": str(user.get("userName") or "").strip() or None,
        "name": str(user.get("name") or "").strip() or None,
        "email": str(user.get("email") or "").strip() or None,
        "org": user.get("org") if isinstance(user.get("org"), dict) else None,
        "keyName": key_name,
        "authenticatedAt": stamp,
        "apiKey": api_key,
    }


def upsert(store: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    """Dodaj konto albo odśwież istniejące (to samo ``userId``) — bez duplikatów."""

    accounts = [item for item in store.get("accounts", []) if item.get("userId") != record["userId"]]
    accounts.append(record)
    store["accounts"] = accounts
    return store


def find(store: dict[str, Any], user_id: str) -> dict[str, Any] | None:
    for item in store.get("accounts", []):
        if item.get("userId") == user_id:
            return item
    return None


def public_account(record: dict[str, Any], active_id: str | None) -> dict[str, Any]:
    """Konto bez klucza — dokładnie to, co wolno wysłać do renderera."""

    return {
        "userId": record.get("userId"),
        "userName": record.get("userName"),
        "name": record.get("name"),
        "email": record.get("email"),
        "org": record.get("org"),
        "keyName": record.get("keyName"),
        "authenticatedAt": record.get("authenticatedAt"),
        "active": record.get("userId") == active_id,
    }


def public_view(store: dict[str, Any]) -> dict[str, Any]:
    active_id = store.get("active")
    accounts = [public_account(item, active_id) for item in store.get("accounts", [])]
    return {
        "active": active_id,
        "accounts": accounts,
        "count": len(accounts),
    }


# --------------------------------------------------------------------------- #
# Walidacja klucza
# --------------------------------------------------------------------------- #


def validate_key(
    api_key: str,
    *,
    fetch: Callable[..., Any] | None = None,
    base: str | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """``GET /alpha/whoami`` z kluczem; zwraca obiekt ``user``.

    Komunikaty nie zawierają klucza ani jego fragmentu — także wtedy, gdy
    usługa odeśle go w treści błędu.
    """

    key = (api_key or "").strip()
    if not key:
        raise AccountError("brak kodu do autoryzacji", 400)
    if len(key) < 16 or any(char.isspace() for char in key):
        raise AccountError("to nie wygląda na klucz Command Code", 400)

    request = urllib.request.Request(
        f"{base or api_base()}/alpha/whoami",
        headers={
            "Authorization": f"Bearer {key}",
            "accept": "application/json",
            "user-agent": "command-code/1.88.5",
        },
    )
    opener = fetch or urllib.request.urlopen
    try:
        with opener(request, timeout=timeout) as response:  # type: ignore[union-attr]
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:  # type: ignore[attr-defined]
        if exc.code in (401, 403):
            raise AccountError("klucz odrzucony przez Command Code", 400) from exc
        raise AccountError(f"Command Code odpowiedziało {exc.code}", 502) from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:  # type: ignore[attr-defined]
        raise AccountError("nie udało się połączyć z Command Code", 502) from exc

    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise AccountError("odpowiedź /alpha/whoami nie jest JSON-em", 502) from exc
    user = payload.get("user") if isinstance(payload, dict) else None
    if not isinstance(user, dict):
        raise AccountError("odpowiedź /alpha/whoami nie zawiera użytkownika", 502)
    return user


def authorize(
    api_key: str,
    *,
    store_path: Path | None = None,
    fetch: Callable[..., Any] | None = None,
    key_name: str = "ccp-panel",
) -> dict[str, Any]:
    """Waliduj klucz i dodaj konto do magazynu. Nie przełącza aktywnego konta."""

    user = validate_key(api_key, fetch=fetch)
    record = account_record(user, api_key.strip(), key_name=key_name)
    store = load_store(store_path)
    upsert(store, record)
    save_store(store, store_path)
    return public_account(record, store.get("active"))


# --------------------------------------------------------------------------- #
# Przełączanie aktywnego konta
# --------------------------------------------------------------------------- #


def write_auth_file(record: dict[str, Any], path: Path | None = None) -> Path:
    """Zapisz ``auth.json`` w formacie CLI (0600, atomowo)."""

    target = path or auth_path()
    payload = {
        "apiKey": record["apiKey"],
        "userId": record.get("userId"),
        "userName": record.get("userName") or "",
        "keyName": record.get("keyName") or "ccp-panel",
        "authenticatedAt": record.get("authenticatedAt"),
    }
    _atomic_write(target, payload)
    return target


def _wait_running(service_module: Any, settings: Any, seconds: float, sleep: Callable[[float], None]) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        status = service_module.collect_status(settings)
        if status.get("state") == "running":
            return True
        if time.monotonic() >= deadline:
            return False
        sleep(0.25)


def activate(
    user_id: str,
    settings: Any = None,
    *,
    store_path: Path | None = None,
    auth_file: Path | None = None,
    runner: Callable[..., Any] | None = None,
    service_module: Any = None,
    validator: Callable[[str], Any] | None = None,
    wait_seconds: float = 10.0,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Ustaw konto jako aktywne: zapis ``auth.json`` + restart usługi.

    Proxy trzyma klucz w pamięci 60 s, więc bez restartu przełączenie „zadziała”
    dopiero po minucie — a użytkownik uznałby, że przycisk nie działa.
    """

    if service_module is None:  # pragma: no cover — import w runtime
        import service as service_module  # noqa: PLC0415

    store = load_store(store_path)
    record = find(store, user_id)
    if record is None:
        raise AccountError("nie ma takiego konta w magazynie", 404)
    if not record.get("apiKey"):
        raise AccountError("konto nie ma zapisanego klucza", 400)

    # Klucz mógł zostać odwołany od czasu dodania konta. Sprawdzamy przed
    # zapisem: nieudane przełączenie nie może zostawić auth.json na martwym
    # kluczu ani zmienić aktywnego konta. Awaria sieci nie jest odrzuceniem
    # klucza — blokowanie przełączenia offline byłoby gorsze niż ostrzeżenie.
    offline_warning: str | None = None
    check = validator or (lambda key: validate_key(key))
    try:
        check(record["apiKey"])
    except AccountError as exc:
        if exc.status == 502:
            offline_warning = f"klucza nie udało się sprawdzić ({exc}) — konto przełączone bez weryfikacji"
        else:
            raise AccountError(f"konto nieautoryzowane: {exc}", 400) from exc

    target = auth_file or auth_path()
    try:
        previous_auth = target.read_bytes()
    except OSError:
        previous_auth = None

    write_auth_file(record, auth_file)
    run = runner or service_module.run_command
    # Unit z ustawień wtyczki, nie zaszyty: instalacja może wskazać inny unit.
    unit = getattr(settings, "unit", None) or getattr(service_module, "UNIT_DEFAULT", "ccp.service")
    ok, _out, err = run(["systemctl", "--user", "restart", unit])
    if not ok:
        # auth.json już wskazuje nowe konto, a usługa nie wstała — przywracamy
        # poprzedni plik, żeby dysk i magazyn mówiły to samo.
        if previous_auth is not None:
            _atomic_write_bytes(target, previous_auth)
        else:
            try:
                target.unlink()
            except OSError:
                pass
        raise AccountError(
            (err or "").strip().splitlines()[-1] if (err or "").strip() else "restart ccp.service nie powiódł się",
            502,
        )

    store["active"] = user_id
    save_store(store, store_path)

    running = _wait_running(service_module, settings, wait_seconds, sleep) if settings is not None else True
    return {
        "ok": running,
        "active": user_id,
        "service_restarted": True,
        "warning": offline_warning,
        "error": None if running else "usługa nie wróciła w wyznaczonym czasie",
    }
# --------------------------------------------------------------------------- #
# Autoryzacja kodem z przeglądarki (T4)
# --------------------------------------------------------------------------- #

#: Strona logowania Command Code i parametr, którym wraca do lokalnego callbacku.
#: Kształt wzięty z bundla CLI 1.88.5 (``buildCommandAuthUrl``): strona odsyła
#: ``apiKey, state, userId, userName, keyName`` na ``127.0.0.1:<port>/callback``.
STUDIO_DEFAULT = "https://commandcode.ai"
AUTH_TTL_SECONDS = 300.0
AUTH_PATH = "/studio/auth/cli"


def studio_base() -> str:
    return (os.environ.get("CCP_STUDIO_BASE") or STUDIO_DEFAULT).rstrip("/")


def auth_url(port: int, state: str) -> str:
    callback = f"http://127.0.0.1:{port}/callback"
    query = urlencode({"callback": callback, "state": state, "mode": "redirect"})
    return f"{studio_base()}{AUTH_PATH}?{query}"


@dataclass
class AuthSession:
    state: str
    created: float
    port: int
    status: str = "waiting"  # waiting | authorized | error | expired
    account: dict[str, Any] | None = None
    error: str | None = None


class AuthBroker:
    """Jednorazowe sesje logowania: ``state`` + lokalny callback + pole kodu.

    Callback słucha tylko na 127.0.0.1 i tylko do pierwszej dostawy. ``state``
    jest porównywany w stałym czasie i jednorazowy; po TTL sesja wygasa.
    Request line zawiera ``apiKey`` w query, więc logowanie żądań jest wyłączone
    — inaczej sekret trafiłby do journala.
    """

    def __init__(
        self,
        *,
        ttl: float = AUTH_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        authorize_fn: Callable[..., dict[str, Any]] | None = None,
        listen: bool = True,
    ) -> None:
        self.ttl = ttl
        self.clock = clock
        self._authorize = authorize_fn or authorize
        self._listen = listen
        self._sessions: dict[str, AuthSession] = {}
        self._servers: dict[str, Any] = {}
        self._lock = threading.Lock()

    # -- sesje ------------------------------------------------------------- #

    def start(self) -> dict[str, Any]:
        # Jedna sesja naraz: poprzedni listener zamykamy, żeby wielokrotne
        # kliknięcie „Otwórz stronę logowania” nie zostawiało portów i wątków.
        self._close_waiting()
        state = secrets.token_urlsafe(32)
        server = None
        port = 0
        if self._listen:
            server, port = self._bind_listener(state)
        session = AuthSession(state=state, created=self.clock(), port=port)
        with self._lock:
            self._sessions[state] = session
            if server is not None:
                self._servers[state] = server
                threading.Thread(target=server.serve_forever, name="ccp-auth-callback", daemon=True).start()
        expires = datetime.now().astimezone().timestamp() + self.ttl
        return {
            "state": state,
            "url": auth_url(port, state) if port else auth_url(0, state),
            "port": port or None,
            "expires_at": datetime.fromtimestamp(expires).astimezone().isoformat(timespec="seconds"),
            "ttl_seconds": int(self.ttl),
        }

    def _bind_listener(self, state: str) -> tuple[Any, int]:
        broker = self

        class Handler(BaseHTTPRequestHandler):
            # Strona logowania oddaje payload byle jak: raz query stringiem
            # (GET), raz formularzem albo JSON-em (POST). CLI obsługuje oba
            # warianty i my też musimy — inaczej przeglądarka dostaje 501.
            def do_GET(self):  # noqa: N802 — nazwa narzucona przez http.server
                self._handle()

            def do_POST(self):  # noqa: N802
                self._handle()

            def _handle(self):
                parsed = urlparse(self.path)
                # Tolerancja na końcowy ukośnik: strona raz woła /callback, raz /callback/.
                if parsed.path.rstrip("/") != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                params = {key: values[0] for key, values in parse_qs(parsed.query).items()}
                params.update(self._body_params())
                try:
                    # Bez podstawiania własnego `state`: kod bez state to żądanie
                    # z obcej strony, nie powrót z logowania.
                    broker.deliver(params)
                    body = _CALLBACK_OK_HTML
                    self.send_response(200)
                except AccountError as exc:
                    body = _CALLBACK_ERROR_HTML.format(message=html.escape(str(exc)))
                    self.send_response(exc.status if 400 <= exc.status < 600 else 400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body.encode("utf-8"))

            def _body_params(self) -> dict[str, Any]:
                try:
                    length = int(self.headers.get("content-length") or 0)
                except (TypeError, ValueError):
                    return {}
                if length <= 0:
                    return {}
                if length > 64 * 1024:
                    return {}
                raw = self.rfile.read(length)
                content_type = (self.headers.get("content-type") or "").lower()
                text = raw.decode("utf-8", "replace")
                if "json" in content_type:
                    try:
                        data = json.loads(text)
                    except ValueError:
                        return {}
                    return data if isinstance(data, dict) else {}
                # Formularz (`application/x-www-form-urlencoded`) albo brak typu.
                return {key: values[0] for key, values in parse_qs(text).items()}

            def log_message(self, *args):  # noqa: D401 — celowo nic nie logujemy
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        return server, int(server.server_address[1])

    def _close_waiting(self) -> None:
        with self._lock:
            stale = [key for key, session in self._sessions.items() if session.status == "waiting"]
        for key in stale:
            self.cancel(key)

    def _stop_listener(self, state: str) -> None:
        server = self._servers.pop(state, None)
        if server is None:
            return
        threading.Thread(target=server.shutdown, daemon=True).start()

    def status(self, state: str) -> dict[str, Any]:
        session = self._sessions.get(state)
        if session is None:
            raise AccountError("nie znam tej sesji logowania", 404)
        if session.status == "waiting" and self.clock() - session.created > self.ttl:
            session.status = "expired"
            session.error = "sesja logowania wygasła — zacznij ponownie"
            self._stop_listener(state)
        return {
            "state": state,
            "status": session.status,
            "account": session.account,
            "error": session.error,
        }

    def cancel(self, state: str) -> dict[str, Any]:
        session = self._sessions.get(state)
        if session is not None and session.status == "waiting":
            session.status = "expired"
            session.error = "anulowano"
        self._stop_listener(state)
        return {"ok": True, "state": state}

    # -- dostawa kodu ------------------------------------------------------ #

    def deliver(self, params: dict[str, Any]) -> dict[str, Any]:
        """Przyjmij payload callbacku: ``state`` + ``apiKey``.

        ``state`` jest obowiązkowy i porównywany w stałym czasie — bez niego
        dowolna strona w przeglądarce mogłaby podać własne konto przez lokalny
        listener. Cała sekwencja (sprawdzenie → walidacja klucza → zapis stanu)
        trzyma blokadę, więc jednorazowość nie jest check-then-act.
        """

        state = str(params.get("state") or "")
        if not state:
            raise AccountError("brak kodu sesji w odpowiedzi logowania", 403)
        key = str(params.get("apiKey") or "").strip()

        with self._lock:
            session = self._sessions.get(state)
            if session is None or not hmac.compare_digest(session.state, state):
                raise AccountError("kod z nieznanej sesji logowania", 403)
            if session.status == "authorized":
                # Ten sam kod wrócił drugi raz (callback + wklejony adres):
                # to nie błąd, konto jest już dodane.
                return {"status": "authorized", "account": session.account}
            if session.status == "expired" or self.clock() - session.created > self.ttl:
                session.status = "expired"
                raise AccountError("kod wygasł — zacznij logowanie ponownie", 410)
            if not key:
                raise AccountError("strona logowania nie odesłała klucza — zaloguj się ponownie", 400)

            try:
                account = self._authorize(key)
            except AccountError as exc:
                session.status = "error"
                session.error = str(exc)
                self._stop_listener(state)
                raise
            session.status = "authorized"
            session.account = account
            session.error = None
        self._stop_listener(state)
        return {"status": "authorized", "account": account}

    def complete_with_code(self, text: str) -> dict[str, Any]:
        """Pole „kod”: cały URL callbacku albo sam klucz ``cmdc_…``."""

        raw = (text or "").strip()
        if not raw:
            raise AccountError("wklej kod z przeglądarki albo klucz Command Code", 400)
        if len(raw) > 4096:
            raise AccountError("to nie wygląda na kod z przeglądarki", 400)

        if raw.lower().startswith(("http://", "https://")):
            parsed = urlparse(raw)
            params = {key: values[0] for key, values in parse_qs(parsed.query).items()}
            if not params.get("apiKey"):
                raise AccountError("w tym adresie nie ma klucza — skopiuj cały adres z paska przeglądarki", 400)
            if not params.get("state"):
                # Adres bez `state` to nie powrót z logowania. Autoryzacja takiego
                # adresu pozwalałaby podsunąć komuś link dodający cudze konto.
                raise AccountError(
                    "adres nie zawiera parametru state — użyj przycisku logowania "
                    "albo wklej sam klucz Command Code",
                    400,
                )
            return self.deliver(params)

        if " " in raw or "\n" in raw:
            raise AccountError("kod nie może zawierać spacji — wklej sam adres albo klucz", 400)
        return {"status": "authorized", "account": self._authorize(raw)}


_CALLBACK_OK_HTML = """<!doctype html><html lang="pl"><meta charset="utf-8">
<title>DirtyProxy</title><body style="font:14px system-ui;padding:2rem">
<h1 style="font-size:1.1rem">Konto autoryzowane</h1>
<p>Możesz wrócić do Hermesa — okno DirtyProxy pokaże nowe konto.</p></body></html>"""

_CALLBACK_ERROR_HTML = """<!doctype html><html lang="pl"><meta charset="utf-8">
<title>DirtyProxy</title><body style="font:14px system-ui;padding:2rem">
<h1 style="font-size:1.1rem">Autoryzacja nie powiodła się</h1>
<p>{message}</p><p>Wróć do okna DirtyProxy i spróbuj ponownie.</p></body></html>"""

