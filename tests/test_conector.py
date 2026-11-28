"""Conector con el TPV: traducción a códigos de PizzaGest, cola del servidor, WebSocket y cola del conector."""
import json
import os
import sys
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import config
from conector import servidor
from conector.servidor import ColaTPV, cargar_codigos, normalizar_telefono, traducir

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "conector", "pizzeria"))
from cola import Cola  # noqa: E402

CODIGOS = {("prosciutto", "mediana"): "PMPR", ("coca-cola", "unico"): "LCC"}


def _datos(**cambios):
    d = {
        "tipo_pedido": "domicilio", "nombre_cliente": "Adrián", "telefono": "+34600112233",
        "direccion": "C/ Real 12", "forma_pago": "efectivo", "paga_con": 50.0,
        "items": [
            {"nombre": "Prosciutto", "talla": "Mediana", "cantidad": 2, "precio": "9,60€", "extras": [],
             "sin": [], "mitad": None, "masa": None},
            {"nombre": "Coca-Cola", "talla": "unico", "cantidad": 1, "precio": "2,80€", "extras": [], "sin": [],
             "mitad": None, "masa": None},
        ],
        "total": 22.0, "notas": "",
    }
    d.update(cambios)
    return d


# ── Traducción ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("entrada,esperado", [
    ("+34600112233", "600112233"), ("0034 958 32 35 17", "958323517"), ("600112233", "600112233"),
    ("anonymous", None), ("", None), (None, None), ("+447700900123", None),
])
def test_normalizar_telefono(entrada, esperado):
    assert normalizar_telefono(entrada) == esperado


def test_traducir_ok():
    p, problemas = traducir(_datos(), CODIGOS)
    assert problemas == []
    assert p["lineas"] == [{"codigo": "PMPR", "cantidad": 2, "descripcion": "Prosciutto (mediana)"},
                           {"codigo": "LCC", "cantidad": 1, "descripcion": "Coca-Cola"}]
    assert p["cliente"] == {"nombre": "Adrián", "telefono": "600112233"}
    assert p["tipo"] == "domicilio" and p["direccion"] == "C/ Real 12"
    assert any("C/ Real 12" in a for a in p["avisos"]) and any("50.00" in a for a in p["avisos"])


def test_traducir_sin_codigo_o_sin_telefono():
    items = [{"nombre": "Barbacoa", "talla": "grande", "cantidad": 1}]
    _, problemas = traducir(_datos(items=items, telefono="anonymous"), CODIGOS)
    assert any("Barbacoa (grande)" in x for x in problemas)
    assert any("teléfono" in x for x in problemas)


def test_traducir_extras_van_como_avisos():
    items = [{"nombre": "Prosciutto", "talla": "mediana", "cantidad": 1, "extras": [{"nombre": "Queso", "precio": 1}],
              "sin": ["cebolla"], "mitad": "Barbacoa", "masa": "fina"}]
    p, problemas = traducir(_datos(items=items, tipo_pedido="recoger", direccion=None), CODIGOS)
    assert problemas == [] and p["direccion"] is None
    assert p["avisos"] == ["Prosciutto (mediana): mitad Barbacoa; extra Queso; sin cebolla; masa fina",
                           "Paga con 50.00 €"]


def test_codigos_atracon():
    """El fichero real de códigos: solo emparejamientos fiables, y todos tecleables."""
    codigos = cargar_codigos(os.path.join(os.path.dirname(os.path.dirname(__file__)), "cartas", "atracon.json"))
    if not codigos:
        pytest.skip("sin cartas/atracon_codigos.json")
    assert codigos[("prosciutto", "mediana")] == "PMPR"
    assert codigos[("coca-cola", "unico")] == "LCC"
    assert codigos[("baguette pollo a la parrilla", "unico")] == "BAPOPA"
    assert all(c.isascii() and c.isalnum() for c in codigos.values())


# ── Cola del servidor ───────────────────────────────────────────────────────

@pytest.fixture
def cola_srv(tmp_path):
    return ColaTPV(tmp_path / "cola.sqlite", CODIGOS)


def test_cola_servidor_estados(cola_srv):
    pid, estado = cola_srv.encolar(_datos())
    assert estado == "pendiente"
    assert [p["pedido_id"] for p in cola_srv.por_enviar()] == [pid]
    cola_srv.marcar_enviado(pid)
    assert cola_srv.por_enviar() == []               # recién enviado: no se reenvía aún
    assert len(cola_srv.por_enviar(todos=True)) == 1  # al reconectar, sí
    assert cola_srv.actualizar(pid, "recibido")
    assert cola_srv.por_enviar(todos=True) == []
    assert cola_srv.actualizar(pid, "introducido")
    assert not cola_srv.actualizar(pid, "recibido")   # un ack tardío no hace retroceder
    assert cola_srv.estado(pid)["estado"] == "introducido"
    assert not cola_srv.actualizar("no-existe", "recibido")


def test_cola_servidor_no_enviable_y_alarmas(cola_srv):
    pid_malo, estado = cola_srv.encolar(_datos(telefono="anonymous"))
    assert estado == "no_enviable"
    assert cola_srv.por_enviar(todos=True) == []
    assert not cola_srv.actualizar(pid_malo, "introducido")
    pid_ok, _ = cola_srv.encolar(_datos())
    assert [a[0] for a in cola_srv.para_alarma(minutos=3)] == [pid_malo]   # el atascado aún no
    assert {a[0] for a in cola_srv.para_alarma(minutos=-1)} == {pid_malo, pid_ok}
    cola_srv.marcar_alarmado(pid_malo)
    assert [a[0] for a in cola_srv.para_alarma(minutos=-1)] == [pid_ok]


def test_ip_permitida(monkeypatch):
    monkeypatch.setattr(config, "CONECTOR_REDES", "100.64.0.0/10,fd7a:115c:a1e0::/48")
    assert servidor._ip_permitida("100.101.102.103")
    assert servidor._ip_permitida("fd7a:115c:a1e0::1")
    assert not servidor._ip_permitida("127.0.0.1")       # lo que llega por ngrok
    assert not servidor._ip_permitida("45.8.65.66")
    assert not servidor._ip_permitida("testclient")


# ── WebSocket /conector ─────────────────────────────────────────────────────

@pytest.fixture
def cliente(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONECTOR_TOKEN", "secreto")
    monkeypatch.setattr(servidor, "_ip_permitida", lambda host: True)
    cola = ColaTPV(tmp_path / "cola.sqlite", CODIGOS)
    monkeypatch.setattr(servidor, "_cola", cola)
    app = FastAPI()
    app.include_router(servidor.router)
    return TestClient(app), cola


def test_ws_rechaza_token_malo(cliente):
    tc, _ = cliente
    with pytest.raises(WebSocketDisconnect):
        with tc.websocket_connect("/conector", headers={"Authorization": "Bearer otro"}) as ws:
            ws.receive_text()


def test_ws_entrega_y_acks(cliente):
    tc, cola = cliente
    pid1, _ = cola.encolar(_datos())   # encolado con el conector apagado
    with tc.websocket_connect("/conector", headers={"Authorization": "Bearer secreto"}) as ws:
        msg = json.loads(ws.receive_text())
        assert msg["tipo"] == "pedido" and msg["pedido"]["pedido_id"] == pid1
        ws.send_text(json.dumps({"tipo": "ack", "pedido_id": pid1, "estado": "recibido"}))

        pid2, _ = cola.encolar(_datos(nombre_cliente="Laura"))   # llega con el conector conectado
        msg = json.loads(ws.receive_text())
        assert msg["pedido"]["pedido_id"] == pid2 and msg["pedido"]["cliente"]["nombre"] == "Laura"
        ws.send_text(json.dumps({"tipo": "ack", "pedido_id": pid1, "estado": "introducido"}))
        ws.send_text(json.dumps({"tipo": "ack", "pedido_id": pid2, "estado": "revisar", "detalle": "cliente nuevo"}))
        fin = time.time() + 3
        while time.time() < fin and cola.estado(pid2)["estado"] != "revisar":
            time.sleep(0.05)
    assert cola.estado(pid1)["estado"] == "introducido"
    assert cola.estado(pid2) == {"estado": "revisar", "detalle": "cliente nuevo", "alarmado": False}


def test_ws_reenvia_lo_no_confirmado_al_reconectar(cliente):
    tc, cola = cliente
    pid, _ = cola.encolar(_datos())
    with tc.websocket_connect("/conector", headers={"Authorization": "Bearer secreto"}) as ws:
        assert json.loads(ws.receive_text())["pedido"]["pedido_id"] == pid
        # se corta sin mandar el ack
    with tc.websocket_connect("/conector", headers={"Authorization": "Bearer secreto"}) as ws:
        assert json.loads(ws.receive_text())["pedido"]["pedido_id"] == pid


# ── Cola del conector (PC de la pizzería) ───────────────────────────────────

def test_cola_conector(tmp_path):
    cola = Cola(tmp_path / "cola.sqlite")
    p1, _ = traducir(_datos(), CODIGOS)
    p2, _ = traducir(_datos(nombre_cliente="Laura"), CODIGOS)
    assert cola.guardar(p1) == "recibido"
    time.sleep(0.01)
    cola.guardar(p2)
    assert cola.guardar(p1) == "recibido"            # reenvío del servidor: no se duplica
    assert cola.resumen() == {"pendiente": 2}
    assert cola.siguiente()["pedido_id"] == p1["pedido_id"]   # en orden de llegada

    cola.marcar(p1["pedido_id"], "introducido")
    assert cola.guardar(p1) == "introducido"         # si el servidor lo reenvía, se le dice que ya está
    assert cola.siguiente()["pedido_id"] == p2["pedido_id"]

    acks = {pid: est for pid, est, _ in cola.acks_pendientes()}
    assert acks == {p1["pedido_id"]: "introducido", p2["pedido_id"]: "recibido"}
    for pid, est in acks.items():
        cola.ack_enviado(pid, est)
    assert cola.acks_pendientes() == []
    assert len(cola.acks_pendientes(todos_desde=0)) == 2   # al reconectar se repiten

    cola.marcar(p2["pedido_id"], "en_curso")
    assert cola.acks_pendientes() == []              # en_curso sigue siendo "recibido" para el servidor
    assert [p["pedido_id"] for p in cola.recuperar_en_curso()] == [p2["pedido_id"]]
    assert cola.estado(p2["pedido_id"])[0] == "revisar"
    assert cola.siguiente() is None
