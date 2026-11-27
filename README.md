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
| Linux | pełne — usługa przez `systemctl --user` |
| macOS | **best-effort** — brak warstwy launchd |
| Windows | **best-effort** — brak warstwy usług Windows |

Kryterium wsparcia: moduł importuje się i serwer wtyczki startuje. Reszta jest best-effort.
