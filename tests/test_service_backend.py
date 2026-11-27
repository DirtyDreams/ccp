"""Backend usług per-OS: systemd/launchd/SCM dają ten sam format ``Key=Value``.

Sprawdza wyłącznie czyste funkcje i podstawione ``run`` — bez żywego systemd,
launchctl czy sc. Dowód na Windows/macOS to CI, nie ten plik.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("bonsai_service_backend", _HERE / "dashboard" / "service_backend.py")
sb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sb)


def fake_run(returncode=0, out="", err=""):
    calls = []

    def run(args, timeout=None):
        calls.append(list(args))
        return returncode == 0, out, err

    run.calls = calls
    return run


def test_family_follows_platform(monkeypatch):
    monkeypatch.setattr(sb, "sys", type("S", (), {"platform": "darwin"}))
    assert sb.family() == "launchd"


def test_label_strips_service_suffix():
    assert sb.label("bonsai.service") == "bonsai"
    assert sb.label("com.example.proxy") == "com.example.proxy"


def test_systemd_show_passes_properties_and_returns_raw(monkeypatch):
    monkeypatch.setattr(sb, "family", lambda: "systemd")
    monkeypatch.setattr(sb.shutil, "which", lambda name: "/usr/bin/systemctl")
    run = fake_run(out="ActiveState=active\nSubState=running\n")
    raw = sb.show("bonsai.service", run, ("ActiveState", "SubState"))
    assert raw and "ActiveState=active" in raw
    assert run.calls[0][:2] == ["systemctl", "--user"]
    assert run.calls[0][-1] == "ActiveState,SubState"


def test_systemd_show_missing_binary_is_none(monkeypatch):
    monkeypatch.setattr(sb, "family", lambda: "systemd")
    monkeypatch.setattr(sb.shutil, "which", lambda name: None)
    assert sb.show("bonsai.service", fake_run(out="x"), ("ActiveState",)) is None


def test_launchd_show_translates_running_agent():
    run = fake_run(out='{\n\t"Label" = "com.example.proxy";\n\t"PID" = 4242;\n\t"LastExitStatus" = 0;\n};\n')
    raw = sb._launchd_show("gemini-proxy.service", run)
    assert "ActiveState=active" in raw and "MainPID=4242" in raw
    assert run.calls[0] == ["launchctl", "list", "gemini-proxy"]


def test_launchd_show_idle_agent_is_inactive():
    raw = sb._launchd_show("bonsai.service", fake_run(out='{\n\t"Label" = "bonsai";\n};\n'))
    assert "ActiveState=inactive" in raw and "MainPID=0" in raw


def test_launchd_missing_agent_is_none():
    assert sb._launchd_show("bonsai.service", fake_run(returncode=1, err="Could not find service")) is None


def test_windows_show_maps_running_state():
    raw = sb._windows_show("ccp.service", fake_run(out="SERVICE_NAME: ccp\n    STATE   : 4  RUNNING\n"))
    assert "ActiveState=active" in raw and "SubState=running" in raw


def test_windows_show_maps_stopped_state():
    raw = sb._windows_show("ccp.service", fake_run(out="    STATE   : 1  STOPPED\n"))
    assert "ActiveState=inactive" in raw


def test_windows_missing_service_is_none():
    """sc zwraca 1060 dla nieistniejącej usługi — to brak unitu, nie błąd."""
    assert sb._windows_show("ccp.service", fake_run(returncode=1, err="[SC] OpenService FAILED 1060")) is None


def test_windows_restart_stops_then_starts(monkeypatch):
    monkeypatch.setattr(sb, "family", lambda: "windows")
    run = fake_run(out="    STATE   : 4  RUNNING\n")
    ok, err = sb.action("ccp.service", "restart", run)
    assert ok and err == ""
    assert run.calls[0] == ["sc", "stop", "ccp"]
    assert run.calls[1] == ["sc", "start", "ccp"]


def test_launchd_restart_kickstarts_the_gui_domain(monkeypatch):
    monkeypatch.setattr(sb, "family", lambda: "launchd")
    monkeypatch.setattr(sb.os, "getuid", lambda: 501)
    run = fake_run()
    ok, _err = sb.action("bonsai.service", "restart", run)
    assert ok and run.calls[0] == ["launchctl", "kickstart", "-k", "gui/501/bonsai"]


def test_journal_is_empty_off_systemd(monkeypatch):
    monkeypatch.setattr(sb, "family", lambda: "launchd")
    assert sb.journal("bonsai.service", fake_run(out="log"), 4) == ""
    monkeypatch.setattr(sb, "family", lambda: "windows")
    assert sb.journal("bonsai.service", fake_run(out="log"), 4) == ""


def test_systemd_action_reports_stderr(monkeypatch):
    monkeypatch.setattr(sb, "family", lambda: "systemd")
    ok, err = sb.action("bonsai.service", "start", fake_run(returncode=1, err="Failed to start"))
    assert not ok and "Failed to start" in err
