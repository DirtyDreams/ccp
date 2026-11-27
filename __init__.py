"""ccp — wtyczka statusu Command Code proxy.

Połowa agentowa jest pusta: wtyczka nie rejestruje narzędzi, hooków ani
dostawcy pamięci (``provides_tools: []`` w praktyce przez brak sekcji w
``plugin.yaml``). Cała praca dzieje się w ``desktop/plugin.js`` (chip w pasku)
i ``dashboard/plugin_api.py`` (``GET /status``, akcje, ``/beat``).
"""


def register(ctx=None):
    """Kontrakt hosta: wtyczka nie wnosi nic do rdzenia agenta."""

    return None
