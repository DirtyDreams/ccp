# ccp (DirtyProxy)

Kontrolka Command Code proxy (`ccp.service`) w dolnym pasku Hermes Desktop: stan usługi, PID, port, ostatni błąd, start/stop/restart. Panel kont i zużycia limitów. Bez narzędzi agentowych.

## Instalacja

```sh
cp -r ccp ~/.hermes/plugins/ccp
cp ccp/accounts.example.json ccp/accounts.json   # wpisz swój klucz
chmod 600 ccp/accounts.json
hermes plugins enable ccp
```

`accounts.json` jest w `.gitignore` — nigdy nie commituj pliku z prawdziwym kluczem.

## Wsparcie systemów

| System | Status |
|---|---|
| Linux | pełne — `systemctl --user` |
| macOS | **best-effort** — `launchctl list` / `kickstart gui/<uid>/<label>` |
| Windows | **best-effort** — `sc query` / `sc start` / `sc stop`; `MainPID` zostaje puste |

Kryterium wsparcia, sprawdzane w CI na macierzy `ubuntu-latest` / `macos-latest` / `windows-latest`:

```sh
python verify/portability.py
```

Trzy kroki: moduł się importuje i eksportuje `register()`, router dashboardu powstaje, `status` odpowiada bez wyjątku. Reszta jest best-effort.
