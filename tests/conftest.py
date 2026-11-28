import os
import sys

import pytest

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)

from carta import Carta  # noqa: E402

RUTA_CARTA = os.path.join(os.path.dirname(__file__), "carta_prueba.json")


@pytest.fixture
def carta() -> Carta:
    return Carta(RUTA_CARTA)


@pytest.fixture
def agente(carta, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from agent_local import AgenteLocal
    # Los tests no pueden depender de la hora real: el local está abierto (lunes 21:00)
    monkeypatch.setattr(carta, "_ahora", lambda: datetime(2026, 10, 5, 21, 0, tzinfo=ZoneInfo("Europe/Madrid")))
    return AgenteLocal(carta)


def decir(agente, *mensajes: str):
    """Simula lo que ha dicho el cliente (sin llamar al modelo)."""
    for m in mensajes:
        agente.historial.append({"role": "user", "content": m})
