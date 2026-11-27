"""Warstwa HTTP wtyczki ``ccp`` — ``/api/plugins/ccp``.

Hermes importuje ten plik przez ścieżkę jako moduł ``hermes_dashboard_plugin_ccp``
i montuje ``router`` pod własną przestrzenią nazw wtyczki, tylko gdy ``ccp`` jest
w ``plugins.enabled``. Cała logika siedzi w ``service.py``; tutaj są wyłącznie
trasy, kody HTTP i tłumaczenie wyjątków:

    GET  /status            pełny kontrakt stanu
    POST /start|/stop|/restart  ``{ok, status}``; równoległa akcja → 409
    POST /beat              ``{state}`` z paska, dowód renderowania kontrolki

Ścieżka ``service.py`` jest dokładana do ``sys.path`` obok tego pliku, bo host
importuje moduł z pliku i nie ma paczki, w której ``import service`` by działał.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import accounts  # noqa: E402  — po ustawieniu sys.path
import antigravity  # noqa: E402  — wyłącznie `agy -p=/quota`, bez tokenów
import service  # noqa: E402

try:
    from fastapi import APIRouter, HTTPException
    from fastapi.concurrency import run_in_threadpool
except ImportError:  # testy logiki nie potrzebują FastAPI
    APIRouter = None  # type: ignore[assignment]
    HTTPException = None  # type: ignore[assignment]
    run_in_threadpool = None  # type: ignore[assignment]

STATUS_ACTIONS = ("start", "stop", "restart")

#: Jedna instancja brokera na proces: sesje logowania żyją w pamięci gatewaya,
#: a ``state`` jest jednorazowy. Testy podmieniają ten obiekt.
_AUTH_BROKER = accounts.AuthBroker()

router = APIRouter() if APIRouter is not None else None


def _action(fn, settings: service.Settings, **kwargs: Any) -> dict[str, Any]:
    """Wywołaj akcję i zamień ``Busy`` na 409 — reszta wraca jako ``{ok, status}``."""

    try:
        return fn(settings, **kwargs)
    except service.Busy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


if router is not None:

    @router.get("/status")
    def status() -> dict[str, Any]:
        # Pełny kontrakt: stan usługi + limity + prędkość + ostrzeżenia.
        return service.collect_full_status()

    @router.post("/start")
    async def start() -> dict[str, Any]:
        settings = service.load_settings()
        return await run_in_threadpool(_action, service.start, settings)

    @router.post("/stop")
    async def stop() -> dict[str, Any]:
        settings = service.load_settings()
        return await run_in_threadpool(_action, service.stop, settings)

    @router.post("/restart")
    async def restart() -> dict[str, Any]:
        settings = service.load_settings()
        return await run_in_threadpool(_action, service.restart, settings)

    @router.get("/accounts")
    def accounts_list() -> dict[str, Any]:
        # Kontrakt bez kluczy: renderer dostaje nazwy i znacznik aktywnego konta.
        return accounts.public_view(accounts.load_store())

    @router.post("/accounts/switch")
    async def accounts_switch(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        user_id = str((payload or {}).get("userId") or "").strip()
        if not user_id:
            raise HTTPException(status_code=400, detail="brak userId")
        settings = service.load_settings()
        try:
            result = await run_in_threadpool(accounts.activate, user_id, settings)
        except accounts.AccountError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        # Limity i zużycie należą do konta: po przełączeniu cache z poprzedniego
        # konta byłby kłamstwem przez dobre 30 s.
        service.invalidate_usage()
        status = await run_in_threadpool(service.collect_full_status, settings)
        return {**result, "status": status}

    def _account_error(exc: accounts.AccountError) -> "HTTPException":
        return HTTPException(status_code=exc.status, detail=str(exc))

    @router.post("/auth/start")
    def auth_start() -> dict[str, Any]:
        # Zwraca adres strony logowania i ``state``; klucz wraca osobną drogą.
        return _AUTH_BROKER.start()

    @router.get("/auth/status")
    def auth_status(state: str = "") -> dict[str, Any]:
        try:
            return _AUTH_BROKER.status(state.strip())
        except accounts.AccountError as exc:
            raise _account_error(exc) from exc

    @router.post("/auth/code")
    async def auth_code(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        code = str((payload or {}).get("code") or "")
        try:
            result = await run_in_threadpool(_AUTH_BROKER.complete_with_code, code)
        except accounts.AccountError as exc:
            raise _account_error(exc) from exc
        return {**result, "accounts": accounts.public_view(accounts.load_store())}

    @router.post("/auth/cancel")
    def auth_cancel(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return _AUTH_BROKER.cancel(str((payload or {}).get("state") or ""))

    @router.post("/beat")
    def beat(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload or {}
        record = service.write_beat(str(body.get("state") or "unknown"))
        return {"ok": True, **record}

    @router.get("/antigravity/status")
    def antigravity_status(refresh: bool = False) -> dict[str, Any]:
        # Limity Antigravity: `agy -p=/quota` po stronie backendu, cache 60 s.
        # Błąd agy jest częścią payloadu (``ok: false`` + ``error``), nie 500 —
        # zakładka ma pokazać powód, a nie pusty ekran.
        return antigravity.status_payload(refresh=refresh)

    @router.post("/antigravity/refresh")
    async def antigravity_refresh() -> dict[str, Any]:
        return await run_in_threadpool(antigravity.status_payload, refresh=True)
