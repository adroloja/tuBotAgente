"""Reservas de mesa por teléfono contra el SaaS (sin red: cliente falso). Ahora = lunes 5/10/2026 21:00, abre 12:00-23:30."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import config
from agent_local import AgenteLocal
from saas import CartaSaaS, ErrorSaaS, _horas_cercanas, _tramos_horas
from conftest import decir
from test_saas import ClienteFalso

AHORA = datetime(2026, 10, 5, 21, 0, tzinfo=ZoneInfo("Europe/Madrid"))


def _slots(desde="21:30", hasta="22:30", ocupadas=()):
    h, horas = [int(x) for x in desde.split(":")], []
    m, fin = h[0] * 60 + h[1], int(hasta[:2]) * 60 + int(hasta[3:])
    while m <= fin:
        horas.append(f"{m // 60:02d}:{m % 60:02d}")
        m += 15
    return [{"time": t, "reservedAt": f"2026-10-05T{t}:00", "available": t not in ocupadas} for t in horas]


class ClienteReservas(ClienteFalso):
    def __init__(self):
        super().__init__()
        self.local_.update({"reservationsEnabled": True, "reservationMinAdvanceMinutes": 30, "reservationMaxPartySize": 12,
                            "reservationMaxDaysAhead": 30})
        self.slots = _slots()
        self.consultas, self.reservas, self.anuladas = [], [], []
        self.fallo_reserva = None
        self.del_telefono = [{"code": "RSV7K2", "status": "CONFIRMED", "reservedAt": "2026-10-06T21:00:00",
                              "partySize": 4, "customerName": "Ana"}]

    def disponibilidad_mesa(self, fecha, personas, hora=None):
        self._caida()
        self.consultas.append((fecha, personas, hora))
        return {"date": fecha, "partySize": personas, "slots": self.slots,
                "message": None if any(s["available"] for s in self.slots) else "No quedan mesas"}

    def crear_reserva(self, cuerpo, clave):
        self._caida()
        if self.fallo_reserva:
            raise self.fallo_reserva
        self.reservas.append((cuerpo, clave))
        return {"code": "RSV9Q1", "status": "PENDING", "tableName": "T4", "reservedAt": cuerpo["reservedAt"],
                "partySize": cuerpo["partySize"]}

    def reservas_de(self, telefono):
        return list(self.del_telefono)

    def cancelar_reserva(self, codigo):
        self.anuladas.append(codigo)
        return {"code": codigo, "status": "CANCELLED"}


@pytest.fixture(autouse=True)
def _config(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SAAS_PEDIDOS_DIR", str(tmp_path / "saas"))
    monkeypatch.setattr(config, "SAAS_REFRESCO_S", 0.0)


@pytest.fixture
def cliente():
    return ClienteReservas()


@pytest.fixture
def agente(cliente, monkeypatch):
    carta = CartaSaaS(cliente)
    monkeypatch.setattr(carta, "_ahora", lambda: AHORA)
    a = AgenteLocal(carta)
    a.telefono_cliente = "+34 600 11 22 33"
    return a


def _tool(agente, nombre, **args):
    return agente._ejecutar_tool(nombre, args)


# ── Consultar ──

def test_tools_y_prompt_solo_si_el_local_reserva(agente, cliente, monkeypatch):
    nombres = {t["function"]["name"] for t in agente._tools}
    assert {"consultar_mesa", "reservar_mesa", "mis_reservas", "cancelar_reserva"} <= nombres
    assert "30 minutos de antelación" in agente._system_prompt
    cliente.local_["reservationsEnabled"] = False
    carta = CartaSaaS(cliente)
    assert "consultar_mesa" not in {t["function"]["name"] for t in AgenteLocal(carta)._tools}


def test_reservar_tambien_con_el_local_cerrado(agente):
    assert "consultar_mesa" in {t["function"]["name"] for t in agente._tools_cerrado}


def test_horas_libres_del_dia(agente, cliente):
    cliente.slots = _slots("20:00", "22:30", ocupadas=("21:00", "21:15"))
    r = _tool(agente, "consultar_mesa", personas=4, dia="mañana")
    assert cliente.consultas[-1] == ("2026-10-06", 4, None)
    assert "de 20:00 a 20:45 y de 21:30 a 22:30" in r


def test_hay_mesa_a_esa_hora(agente, cliente):
    r = _tool(agente, "consultar_mesa", personas=2, dia="hoy", hora="22:00")
    assert r.startswith("HAY MESA") and cliente.consultas[-1] == ("2026-10-05", 2, "22:00")


def test_ocupada_o_reservada_ofrece_las_mas_cercanas(agente, cliente):
    cliente.slots = _slots(ocupadas=("22:00",))
    r = _tool(agente, "consultar_mesa", personas=2, dia="hoy", hora="22:00")
    assert r.startswith("No hay mesa") and "ocupadas o reservadas" in r
    assert "Horas libres más cercanas ese día: 21:30, 21:45, 22:15." in r


def test_antelacion_minima_configurable(agente, cliente):
    r = _tool(agente, "consultar_mesa", personas=2, dia="hoy", hora="21:15")   # ahora son las 21:00
    assert r.startswith("No hay mesa") and "al menos 30 minutos" in r and "21:30" in r
    cliente.local_["reservationMinAdvanceMinutes"] = 60   # lo cambia el dueño
    agente._carta.refrescar(forzar=True)
    assert "al menos 60 minutos" in _tool(agente, "consultar_mesa", personas=2, dia="hoy", hora="21:45")


def test_antelacion_por_defecto_del_env_si_el_saas_no_la_manda(cliente, monkeypatch):
    del cliente.local_["reservationMinAdvanceMinutes"]
    monkeypatch.setattr(config, "RESERVA_ANTELACION_MIN", 45)
    assert CartaSaaS(cliente).antelacion_reserva == 45


def test_grupo_demasiado_grande(agente):
    assert "como mucho para 12" in _tool(agente, "consultar_mesa", personas=20, dia="hoy", hora="22:00")


def test_sin_conexion_no_dice_que_hay_mesa(agente, cliente):
    cliente.caido = True
    assert "NO le digas que hay mesa" in _tool(agente, "consultar_mesa", personas=2, dia="hoy", hora="22:00")


# ── Reservar ──

def _ofrecer(agente, hora="22:00", personas=4):
    decir(agente, f"quiero reservar para {personas} a las {hora}")
    assert _tool(agente, "consultar_mesa", personas=personas, dia="hoy", hora=hora).startswith("HAY MESA")


def test_reserva_completa(agente, cliente):
    _ofrecer(agente)
    decir(agente, "sí, perfecto")
    r = _tool(agente, "reservar_mesa", personas=4, dia="hoy", hora="22:00", nombre_cliente="Adrián", notas="una trona")
    assert r.startswith("Reserva guardada") and "pendiente de que el local la confirme" in r and "RSV9Q1" in r
    cuerpo, clave = cliente.reservas[0]
    assert cuerpo == {"customerName": "Adrián", "customerPhone": "600112233", "reservedAt": "2026-10-05T22:00:00",
                      "partySize": 4, "notes": "una trona"}
    assert clave.startswith("reserva-")
    assert agente.reservas_hechas[0]["codigo"] == "RSV9Q1"


def test_no_reserva_sin_que_el_cliente_diga_que_si(agente, cliente):
    _ofrecer(agente)
    r = _tool(agente, "reservar_mesa", personas=4, dia="hoy", hora="22:00", nombre_cliente="Adrián")
    assert "Todavía no ha confirmado" in r and not cliente.reservas


def test_no_reserva_sin_consultar_o_con_otros_datos(agente, cliente):
    decir(agente, "sí")
    assert "consultar_mesa" in _tool(agente, "reservar_mesa", personas=4, dia="hoy", hora="22:00", nombre_cliente="A")
    _ofrecer(agente)
    decir(agente, "sí")
    assert "consultar_mesa" in _tool(agente, "reservar_mesa", personas=5, dia="hoy", hora="22:00", nombre_cliente="A")
    assert not cliente.reservas


def test_el_saas_rechaza_la_reserva(agente, cliente):
    _ofrecer(agente)
    decir(agente, "vale")
    cliente.fallo_reserva = ErrorSaaS("rechazado", "Ya no quedan mesas a esa hora", "RESERVATION_UNAVAILABLE")
    r = _tool(agente, "reservar_mesa", personas=4, dia="hoy", hora="22:00", nombre_cliente="Adrián")
    assert r.startswith("NO se ha reservado: Ya no quedan mesas") and not agente.reservas_hechas


def test_sin_conexion_al_reservar(agente, cliente):
    _ofrecer(agente)
    decir(agente, "sí")
    cliente.caido = True
    r = _tool(agente, "reservar_mesa", personas=4, dia="hoy", hora="22:00", nombre_cliente="Adrián")
    assert "No le digas que está reservada" in r


# ── Consultar / anular ──

def test_anular_su_reserva(agente, cliente):
    decir(agente, "quiero anular mi reserva")
    r = _tool(agente, "mis_reservas")
    assert "RSV7K2" in r and "mañana a las 21:00" in r and "4 personas" in r
    assert "Todavía no ha confirmado" in _tool(agente, "cancelar_reserva", codigo="RSV7K2")
    decir(agente, "sí, anúlala")
    assert _tool(agente, "cancelar_reserva", codigo="rsv7k2") == "Reserva anulada. Díselo al cliente."
    assert cliente.anuladas == ["RSV7K2"] and agente.reservas_anuladas == ["RSV7K2"]


def test_no_anula_reservas_de_otro_telefono(agente, cliente):
    assert "Primero llama a mis_reservas" in _tool(agente, "cancelar_reserva", codigo="RSV7K2")
    _tool(agente, "mis_reservas")
    decir(agente, "sí")
    assert "no es de ninguna reserva" in _tool(agente, "cancelar_reserva", codigo="OTRA99")
    assert not cliente.anuladas


def test_sin_numero_no_busca_reservas(agente):
    agente.telefono_cliente = None
    assert "No veo el número" in _tool(agente, "mis_reservas")


# ── Utilidades ──

def test_tramos_y_cercanas():
    assert _tramos_horas(["13:00"]) == "a las 13:00"
    assert _tramos_horas(["13:00", "13:15", "20:00"]) == "de 13:00 a 13:15 y a las 20:00"
    assert _horas_cercanas(["20:00", "20:30", "21:30", "23:00"], "21:00") == ["20:00", "20:30", "21:30"]


def test_cambiar_su_reserva(agente, cliente):
    cambios = []
    cliente.cambiar_reserva = lambda codigo, c: cambios.append((codigo, c)) or {
        "code": codigo, "status": "PENDING", "reservedAt": c["reservedAt"], "partySize": 4}
    decir(agente, "quiero cambiar mi reserva a las diez")
    _tool(agente, "mis_reservas")
    assert "Todavía no ha confirmado" in _tool(agente, "cambiar_reserva", codigo="RSV7K2", hora="22:00")
    decir(agente, "sí")
    r = _tool(agente, "cambiar_reserva", codigo="RSV7K2", hora="22:00")   # sin día: el de la reserva (mañana)
    assert cambios == [("RSV7K2", {"reservedAt": "2026-10-06T22:00:00"})]
    assert r.startswith("Reserva cambiada: mañana a las 22:00") and "pendiente" in r


def test_cambio_rechazado_deja_la_reserva_igual(agente, cliente):
    def falla(codigo, c):
        raise ErrorSaaS("rechazado", "A esa hora no quedan mesas", "RESERVATION_UNAVAILABLE")
    cliente.cambiar_reserva = falla
    _tool(agente, "mis_reservas")
    decir(agente, "sí")
    r = _tool(agente, "cambiar_reserva", codigo="RSV7K2", personas=8)
    assert "NO se ha cambiado" in r and "sigue como estaba" in r and not agente.reservas_hechas


def test_usa_la_respuesta_del_backend_para_la_hora_pedida(agente, cliente):
    cliente.disponibilidad_mesa = lambda f, p, h=None: {
        "slots": _slots(), "requestedAvailable": False, "requestedCode": "RESERVATION_OUT_OF_HOURS",
        "requestedMessage": "Ese día se reserva de 13:00 a 15:00 y de 20:00 a 22:30",
        "alternatives": [{"time": "22:15", "available": True}, {"time": "22:30", "available": True}]}
    r = _tool(agente, "consultar_mesa", personas=2, dia="hoy", hora="22:00")
    assert "se reserva de 13:00 a 15:00" in r and "22:15, 22:30" in r
