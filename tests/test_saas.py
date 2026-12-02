"""Carta y comandas del SaaS: conversión, disponibilidad en vivo, reparto por zonas y creación del pedido.
Usa un cliente falso con la forma de las respuestas reales del backend (no necesita red)."""
import copy
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import config
import saas
from agent_local import AgenteLocal
from saas import CartaSaaS, ErrorSaaS
from conftest import decir

MENU = {"sections": [
    {"name": "Pizzas", "disabled": False, "orderTypes": [], "products": [
        {"id": 16, "name": "Barbacoa", "description": "", "available": True, "basePrice": 9.5, "fromPrice": 9.5,
         "ingredients": [{"id": 40, "ingredientId": 7, "ingredientName": "Cebolla"},
                         {"id": 41, "ingredientId": 8, "ingredientName": "Bacon"}],
         "sizes": [{"id": 17, "name": "Individual", "price": 9.5}, {"id": 18, "name": "Familiar", "price": 15.0}],
         "modifierGroups": [
             {"id": 1, "name": "Masa", "minSelect": 1, "maxSelect": 1, "required": True,
              "options": [{"id": 30, "name": "Clásica", "price": 0, "available": True},
                          {"id": 31, "name": "Fina", "price": 0, "available": True}]},
             {"id": 2, "name": "Extras", "minSelect": 0, "maxSelect": 3, "required": False,
              "options": [{"id": 21, "name": "Extra de queso", "price": 1.5, "available": True},
                          {"id": 22, "name": "Extra de bacon", "price": 1.5, "available": False}]}]},
        {"id": 17, "name": "Margarita", "available": False, "basePrice": 8.0, "ingredients": [], "sizes": [],
         "modifierGroups": []},
    ]},
    {"name": "Bebidas", "disabled": False, "orderTypes": [], "products": [
        {"id": 50, "name": "Coca-Cola", "available": True, "basePrice": 2.0, "ingredients": [], "sizes": [],
         "modifierGroups": []}]},
    {"name": "Postres", "disabled": False, "orderTypes": ["TAKEAWAY"], "products": [
        {"id": 60, "name": "Tarta de queso", "available": True, "basePrice": 4.5, "ingredients": [], "sizes": [],
         "modifierGroups": []}]},
    {"name": "Menús", "disabled": True, "orderTypes": [], "products": [
        {"id": 70, "name": "Menú del día", "available": True, "basePrice": 10, "ingredients": [], "sizes": [],
         "modifierGroups": []}]},
]}
LOCAL = {"name": "Pizzería Vesuvio", "slug": "vesuvio", "phone": "958000000", "address": "C/ Mayor 1", "city": "Loja",
         "openingHours": [{"dayOfWeek": d, "openTime": "12:00:00", "closeTime": "23:30:00"}
                          for d in ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")],
         "openNow": True, "takeawayEnabled": True, "deliveryEnabled": True, "onlineOrderingEnabled": True,
         "avgPreparationMinutes": 20, "acceptedPaymentMethods": ["CASH", "CARD"]}
ZONAS = [{"id": 1, "name": "Centro", "fee": 2.0, "minOrder": 12.0, "freeDeliveryFrom": 30.0, "estimatedMinutes": 35, "active": True}]


class ClienteFalso:
    def __init__(self):
        self.menu_, self.local_, self.zonas_ = copy.deepcopy(MENU), copy.deepcopy(LOCAL), copy.deepcopy(ZONAS)
        self.entrega = {"deliverable": True, "zone": {"id": 1}}
        self.total_real = None   # None = el total del presupuesto coincide con lo que se pida
        self.pedidos, self.fallo_crear, self.caido = [], None, False
        self.espera = {"pendingPizzas": 3, "readyMinutes": 17, "deliveryMinutes": 20, "totalMinutes": 37}
        self.error_programado = None   # ErrorSaaS que devuelve el presupuesto si lleva scheduledFor
        self.sin_wait_time = False
        self.fallos_seguidos = -1   # cuántas veces falla crear_pedido antes de funcionar (-1 = siempre)

    def _caida(self):
        if self.caido:
            raise ErrorSaaS("sin_conexion", "no hay conexión")

    def menu(self, timeout=None):
        self._caida()
        return copy.deepcopy(self.menu_)

    def config(self, timeout=None):
        self._caida()
        return {"pizzeria": copy.deepcopy(self.local_), "deliveryZones": copy.deepcopy(self.zonas_)}

    def comprobar_entrega(self, calle, ciudad, codigo_postal=""):
        if isinstance(self.entrega, ErrorSaaS):
            raise self.entrega
        return self.entrega

    def wait_time(self, timeout=None):
        if self.sin_wait_time:
            raise ErrorSaaS("sin_conexion", "no hay conexión")
        return dict(self.espera)

    def presupuesto(self, cuerpo):
        if cuerpo.get("scheduledFor") and self.error_programado:
            raise self.error_programado
        return {} if self.total_real is None else {"total": self.total_real}   # sin total: no hay nada que comparar

    def crear_pedido(self, cuerpo, clave):
        self._caida()
        if self.fallo_crear and self.fallos_seguidos != 0:
            self.fallos_seguidos -= 1   # None/-1 = falla siempre; N = falla N veces y luego funciona
            raise self.fallo_crear
        self.pedidos.append((cuerpo, clave))
        return {"code": "ABC123", "orderNumber": 42, "total": 11.5, "scheduledFor": cuerpo.get("scheduledFor"),
                "estimatedReadyAt": "2026-10-05T21:20:00", "estimatedDeliveryAt": "2026-10-05T21:40:00"
                if cuerpo["type"] == "DELIVERY" else None}


@pytest.fixture(autouse=True)
def _config(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SAAS_PEDIDOS_DIR", str(tmp_path / "saas"))
    monkeypatch.setattr(config, "SAAS_REFRESCO_S", 0.0)


@pytest.fixture
def cliente():
    return ClienteFalso()


@pytest.fixture
def carta_saas(cliente, monkeypatch):
    carta = CartaSaaS(cliente)
    monkeypatch.setattr(carta, "_ahora", lambda: datetime(2026, 10, 5, 21, 0, tzinfo=ZoneInfo("Europe/Madrid")))
    return carta


@pytest.fixture
def agente_saas(carta_saas):
    return AgenteLocal(carta_saas)


def _pedir(agente, tipo="recoger", **kw):
    agente._agregar({"nombre": "Barbacoa", "talla": "individual"} | kw)
    if tipo == "recoger":
        decir(agente, "una barbacoa individual", "para recoger", "me llamo Adrián")
        agente._ejecutar_tool("ver_pedido", {"tipo_pedido": "recoger"})
    else:
        decir(agente, "una barbacoa individual", "a domicilio", "me llamo Adrián", "calle mayor 1", "efectivo")
        agente._ejecutar_tool("ver_pedido", {"tipo_pedido": "domicilio", "direccion": "calle mayor 1"})
    decir(agente, "sí, todo bien")


# ── Conversión de la carta ──

def test_convierte_la_carta(carta_saas):
    assert carta_saas.restaurante["nombre"] == "Pizzería Vesuvio"
    assert [c["categoria"] for c in carta_saas._categorias] == ["Pizzas", "Bebidas", "Postres"]   # "Menús" está desactivada
    assert "barbacoa" in carta_saas._indice and "margarita" not in carta_saas._indice   # Margarita agotada
    assert carta_saas._indice["barbacoa"]["precios"] == {"Individual": "9,50€", "Familiar": "15,00€"}
    assert carta_saas._indice["coca-cola"]["precios"] == {"unico": "2,00€"}
    assert carta_saas.masas == ["clásica", "fina"]
    assert carta_saas.mitad_y_mitad is False
    assert "Extra de queso" in carta_saas.consultar_extras("Pizzas") and "bacon" not in carta_saas.consultar_extras("Pizzas")


def test_horario_y_estado_del_local(carta_saas):
    assert carta_saas.esta_abierto() is True
    assert "ABIERTO" in carta_saas.info_local()


def test_el_agente_ignora_el_interruptor_de_pedidos_online(cliente):
    cliente.local_["onlineOrderingEnabled"] = False   # es un canal telefónico: el SaaS tampoco lo mira
    carta = CartaSaaS(cliente)
    lunes_21h = datetime(2026, 10, 5, 21, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    assert carta.esta_abierto(lunes_21h) is True


def test_solo_acepta_las_formas_de_pago_del_local(cliente):
    cliente.local_["acceptedPaymentMethods"] = ["CARD"]
    assert CartaSaaS(cliente).formas_pago_domicilio == ["tarjeta"]


# ── Disponibilidad en vivo ──

def test_refresca_producto_agotado_y_seccion_desactivada(cliente, carta_saas):
    cliente.menu_["sections"][0]["products"][0]["available"] = False
    cliente.menu_["sections"][1]["disabled"] = True
    assert carta_saas.refrescar() is True
    assert "barbacoa" not in carta_saas._indice
    assert "Bebidas" not in [c["categoria"] for c in carta_saas._categorias]
    assert carta_saas.refrescar() is False   # nada nuevo


def test_refresca_reparto_desactivado(cliente, carta_saas):
    cliente.local_["deliveryEnabled"] = False
    carta_saas.refrescar()
    assert carta_saas.restaurante["servicio_domicilio"] is False
    assert "NO hace reparto" in AgenteLocal(carta_saas)._system_prompt


def test_si_el_saas_se_cae_se_sigue_con_la_ultima_carta(cliente, carta_saas):
    cliente.caido = True
    assert carta_saas.refrescar() is False
    assert "barbacoa" in carta_saas._indice


def test_no_reparte_si_esta_desactivado(cliente, monkeypatch):
    cliente.local_["deliveryEnabled"] = False
    carta = CartaSaaS(cliente)
    monkeypatch.setattr(carta, "_ahora", lambda: datetime(2026, 10, 5, 21, 0, tzinfo=ZoneInfo("Europe/Madrid")))
    a = AgenteLocal(carta)
    a._agregar({"nombre": "Barbacoa", "talla": "individual"})
    decir(a, "a domicilio", "me llamo Adrián", "calle mayor 1")
    assert "no hace reparto" in a._registrar_pedido({"tipo_pedido": "domicilio", "nombre_cliente": "Adrián",
                                                     "direccion": "calle mayor 1", "forma_pago": "efectivo"})


# ── Reparto por zona ──

def test_recargo_de_la_zona_en_el_resumen(agente_saas):
    agente_saas._agregar({"nombre": "Barbacoa", "talla": "familiar"})
    texto = agente_saas._ejecutar_tool("ver_pedido", {"tipo_pedido": "domicilio", "direccion": "calle mayor 1"})
    assert "Recargo de domicilio: 2,00€" in texto and "TOTAL: 17,00€" in texto


def test_envio_gratis_desde_importe(agente_saas):
    agente_saas._agregar({"nombre": "Barbacoa", "talla": "familiar", "cantidad": 2})   # 30 €
    texto = agente_saas._ejecutar_tool("ver_pedido", {"tipo_pedido": "domicilio", "direccion": "calle mayor 1"})
    assert "Recargo" not in texto and "TOTAL: 30,00€" in texto


def test_pedido_minimo_de_la_zona(agente_saas):
    agente_saas._agregar({"nombre": "Coca-Cola"})
    texto = agente_saas._ejecutar_tool("ver_pedido", {"tipo_pedido": "domicilio", "direccion": "calle mayor 1"})
    assert "mínimo" in texto and "12,00€" in texto and agente_saas._resumen_visto_en is None


def test_fuera_de_zona(cliente, agente_saas):
    cliente.entrega = {"deliverable": False, "message": "No repartimos en esa calle"}
    agente_saas._agregar({"nombre": "Barbacoa", "talla": "familiar"})
    assert "No repartimos en esa calle" in agente_saas._ejecutar_tool(
        "ver_pedido", {"tipo_pedido": "domicilio", "direccion": "calle lejana", "codigo_postal": "18999"})


def test_ver_pedido_a_domicilio_sin_direccion_no_da_total(agente_saas):
    agente_saas._agregar({"nombre": "Barbacoa", "talla": "familiar"})
    texto = agente_saas._ejecutar_tool("ver_pedido", {"tipo_pedido": "domicilio"})
    assert "Falta la dirección" in texto and agente_saas._resumen_visto_en is None


def test_sin_cp_no_ubicada_pide_el_codigo_postal(cliente, agente_saas):
    cliente.entrega = {"deliverable": False, "message": "No repartimos en esa calle"}
    agente_saas._agregar({"nombre": "Barbacoa", "talla": "familiar"})
    texto = agente_saas._ejecutar_tool("ver_pedido", {"tipo_pedido": "domicilio", "direccion": "calle mayor 1"})
    assert "código postal" in texto and "fuera" not in texto
    texto = agente_saas._ejecutar_tool("ver_pedido", {"tipo_pedido": "domicilio", "direccion": "calle mayor 1",
                                                     "codigo_postal": "18300"})
    assert "No repartimos en esa calle" in texto   # con CP y sigue sin zona: fuera de reparto de verdad


def test_ingrediente_a_quitar_que_no_esta_en_la_receta_va_en_notas(cliente, agente_saas):
    _pedir(agente_saas, sin=["piña"])
    cuerpo, _ = agente_saas._carta.construir_pedido({"tipo_pedido": "recoger", "nombre_cliente": "A", "items": agente_saas.carrito})
    assert "removedIngredientIds" not in cuerpo["items"][0] and cuerpo["items"][0]["notes"] == "sin piña"


def test_falta_codigo_postal_lo_pregunta(cliente, agente_saas):
    cliente.entrega = ErrorSaaS("rechazado", "postalCode: obligatorio")
    agente_saas._agregar({"nombre": "Barbacoa", "talla": "familiar"})
    assert "postalCode" in agente_saas._ejecutar_tool("ver_pedido", {"tipo_pedido": "domicilio", "direccion": "calle mayor 1"})


def test_secciones_solo_para_recoger(agente_saas):
    agente_saas._agregar({"nombre": "Tarta de queso"})
    decir(agente_saas, "a domicilio")
    assert agente_saas._carta.validar_tipo(agente_saas.carrito, "domicilio") == [
        "Tarta de queso (Postres) no se puede pedir a domicilio"]
    assert agente_saas._carta.validar_tipo(agente_saas.carrito, "recoger") == []


# ── Crear la comanda ──

def test_confirmar_crea_la_comanda(cliente, agente_saas):
    agente_saas.telefono_cliente = "+34 600 11 22 33"
    _pedir(agente_saas, masa="fina", extras=["extra de queso"], sin=["cebolla"])
    cliente.total_real = 9.5 + 1.5
    resultado = agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert resultado.startswith("Pedido registrado"), resultado
    cuerpo, clave = cliente.pedidos[0]
    assert cuerpo["type"] == "TAKEAWAY" and cuerpo["paymentMethod"] == "CASH"
    assert "needsReview" not in cuerpo   # todo identificado: no hace falta que lo revise nadie
    assert cuerpo["customer"] == {"name": "Adrián", "phone": "600112233"}
    linea = cuerpo["items"][0]
    assert linea["productId"] == 16 and linea["sizeId"] == 17 and linea["quantity"] == 1
    assert sorted(linea["modifierOptionIds"]) == [21, 31]            # masa fina + extra de queso
    assert linea["removedIngredientIds"] == [7] and "notes" not in linea   # ingredientId, sin duplicar el texto en notas
    assert agente_saas.pedido_confirmado["saas"]["estado"] == "enviado"
    assert agente_saas.pedido_confirmado["saas"]["codigo"] == "ABC123" and agente_saas.pedido_confirmado["saas"]["numero"] == 42


def test_masa_por_defecto_se_manda_siempre(cliente, agente_saas):
    _pedir(agente_saas)
    cliente.total_real = 9.5
    agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert cliente.pedidos[0][0]["items"][0]["modifierOptionIds"] == [30]   # la masa es obligatoria en el SaaS


def test_comanda_a_domicilio(cliente, agente_saas):
    _pedir(agente_saas, tipo="domicilio", talla="familiar")
    cliente.total_real = 17.0
    r = agente_saas._registrar_pedido({"tipo_pedido": "domicilio", "nombre_cliente": "Adrián", "direccion": "calle mayor 1",
                                       "forma_pago": "efectivo", "paga_con": 20, "codigo_postal": "18300"})
    assert r.startswith("Pedido registrado"), r
    cuerpo = cliente.pedidos[0][0]
    assert cuerpo["type"] == "DELIVERY"
    assert cuerpo["address"] == {"line1": "calle mayor 1", "city": "Loja", "postalCode": "18300"}
    assert cuerpo["cashTendered"] == 20 and cuerpo["paymentMethod"] == "CASH"


def test_confirmar_dos_veces_no_duplica_la_comanda(cliente, agente_saas):
    _pedir(agente_saas)
    agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert "ya está registrado" in agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert len(cliente.pedidos) == 1


def test_el_saas_rechaza_el_pedido(cliente, agente_saas):
    cliente.fallo_crear = ErrorSaaS("rechazado", "Local cerrado", "CLOSED")
    _pedir(agente_saas)
    r = agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert r.startswith("ERROR: pedido NO registrado") and "cerrado" in r
    assert agente_saas.pedido_confirmado is None


def test_total_distinto_al_que_oyo_el_cliente(cliente, agente_saas):
    _pedir(agente_saas)
    cliente.total_real = 10.5    # el SaaS cobra 1 € más que lo que se le dijo
    r = agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert "total real es 10,50€" in r and agente_saas.pedido_confirmado is None
    assert agente_saas._resumen_visto_en is None   # hay que releer el resumen
    assert cliente.pedidos == []


def test_plato_agotado_justo_antes_de_confirmar(cliente, agente_saas):
    _pedir(agente_saas)
    cliente.menu_["sections"][0]["products"][0]["available"] = False
    r = agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert "Barbacoa ya no está disponible" in r and cliente.pedidos == []


def test_sin_conexion_el_pedido_queda_pendiente_y_se_reenvia(cliente, agente_saas, tmp_path):
    _pedir(agente_saas)
    cliente.fallo_crear = ErrorSaaS("sin_conexion", "no hay conexión")
    assert agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"}).startswith("Pedido registrado")
    assert agente_saas.pedido_confirmado["saas"]["estado"] == "pendiente"
    pendientes = list((tmp_path / "saas" / "pendientes").glob("*.json"))
    assert len(pendientes) == 1
    clave = json.loads(pendientes[0].read_text(encoding="utf-8"))["clave"]

    cliente.fallo_crear = None   # vuelve el SaaS
    agente_saas._carta.refrescar(forzar=True)
    assert [c for _, c in cliente.pedidos] == [clave]   # mismo Idempotency-Key
    assert not list((tmp_path / "saas" / "pendientes").glob("*.json"))


def test_un_timeout_se_reintenta_con_la_misma_clave(cliente, agente_saas):
    _pedir(agente_saas)
    cliente.fallo_crear, cliente.fallos_seguidos = ErrorSaaS("dudoso", "no contestó a tiempo"), 1
    agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert agente_saas.pedido_confirmado["saas"]["estado"] == "enviado" and len(cliente.pedidos) == 1


def test_timeout_persistente_queda_pendiente(cliente, agente_saas, tmp_path):
    _pedir(agente_saas)
    cliente.fallo_crear = ErrorSaaS("dudoso", "no contestó a tiempo")
    agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert agente_saas.pedido_confirmado["saas"]["estado"] == "pendiente"
    assert len(list((tmp_path / "saas" / "pendientes").glob("*.json"))) == 1


def test_pendiente_rechazado_al_reenviar_pasa_a_revisar(cliente, agente_saas, tmp_path):
    _pedir(agente_saas)
    cliente.fallo_crear = ErrorSaaS("sin_conexion", "no hay conexión")
    agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    cliente.fallo_crear = ErrorSaaS("rechazado", "Local cerrado", "CLOSED")
    agente_saas._carta.refrescar(forzar=True)
    assert not list((tmp_path / "saas" / "pendientes").glob("*.json"))
    assert len(list((tmp_path / "saas" / "revisars").glob("*.json"))) == 1


def test_pide_revision_si_no_identifica_el_ingrediente_o_hay_alergia(cliente, agente_saas):
    agente_saas.telefono_cliente = "600112233"
    _pedir(agente_saas, sin=["piña"])
    agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián", "notas": "soy celíaco"})
    cuerpo = cliente.pedidos[0][0]
    assert cuerpo["needsReview"] is True
    assert any("piña" in m for m in cuerpo["reviewReasons"]) and any("Alérgeno" in m for m in cuerpo["reviewReasons"])


def test_pago_de_recoger_usa_un_metodo_aceptado(cliente, agente_saas):
    cliente.local_["acceptedPaymentMethods"] = ["CARD"]
    agente_saas._carta.refrescar(forzar=True)
    cuerpo, _ = agente_saas._carta.construir_pedido({"tipo_pedido": "recoger", "nombre_cliente": "A", "items": [
        {"nombre": "Coca-Cola", "talla": "único", "cantidad": 1}]})
    assert cuerpo["paymentMethod"] == "CARD"


def test_producto_con_grupo_obligatorio_desconocido_no_se_toma(cliente, carta_saas):
    cliente.menu_["sections"][1]["products"][0]["modifierGroups"] = [
        {"id": 9, "name": "Sabor", "minSelect": 1, "required": True, "options": [{"id": 1, "name": "Cola", "available": True}]}]
    carta_saas.refrescar()
    _, problemas = carta_saas.construir_pedido({"tipo_pedido": "recoger", "nombre_cliente": "A", "items": [
        {"nombre": "Coca-Cola", "talla": "único", "cantidad": 1}]})
    assert problemas and "Sabor" in problemas[0]


# ── Tiempo estimado en vivo ──

def test_tool_tiempo_estimado_con_la_cola_real(agente_saas):
    assert "tiempo_estimado" in [t["function"]["name"] for t in agente_saas._tools]
    texto = agente_saas._ejecutar_tool("tiempo_estimado", {})
    assert "recoger" in texto and "unos 15 minutos" in texto      # 17 → 15 (redondeado a 5)
    assert "domicilio" in texto and "unos 35 minutos" in texto     # 37 → 35
    assert "3 pizzas en cola" in texto
    assert "unos 35" not in agente_saas._ejecutar_tool("tiempo_estimado", {"tipo_pedido": "recoger"})


def test_info_local_usa_el_tiempo_en_vivo(carta_saas):
    info = carta_saas.info_local()
    assert "unos 15 minutos" in info and "unos 35 minutos" in info


def test_sin_wait_time_se_usa_el_tiempo_fijo(cliente, carta_saas):
    cliente.sin_wait_time = True
    carta_saas._espera_cache = None
    assert "20 minutos" in carta_saas.info_local()   # avgPreparationMinutes del local


def test_carta_json_no_ofrece_tiempo_ni_programar(carta):
    nombres = [t["function"]["name"] for t in carta.tools_para_ollama()]
    assert "tiempo_estimado" not in nombres
    props = next(t for t in carta.tools_para_ollama() if t["function"]["name"] == "ver_pedido")["function"]["parameters"]["properties"]
    assert "hora" not in props


def test_aviso_de_hora_al_confirmar(cliente, agente_saas):
    _pedir(agente_saas)
    r = agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert "Podrá recogerlo en unos 20 minutos, hacia las 21:20" in r


# ── Pedidos programados ──

def _programar(agente, hora="21:00", dia="mañana", tipo="recoger"):
    agente._agregar({"nombre": "Barbacoa", "talla": "individual"})
    decir(agente, "una barbacoa individual", "para recoger", "me llamo Adrián")
    texto = agente._ejecutar_tool("ver_pedido", {"tipo_pedido": tipo, "hora": hora, "dia": dia})
    decir(agente, "sí, todo bien")
    return texto


def test_ver_pedido_programado(agente_saas):
    texto = _programar(agente_saas)
    assert "PEDIDO PROGRAMADO para mañana a las 21:00" in texto and agente_saas.programado is not None


def test_comanda_programada_manda_scheduled_for(cliente, agente_saas):
    _programar(agente_saas)
    r = agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián", "hora": "21:00", "dia": "mañana"})
    assert r.startswith("Pedido registrado") and "Queda programado para mañana a las 21:00" in r
    assert cliente.pedidos[0][0]["scheduledFor"] == "2026-10-06T21:00:00"
    assert agente_saas.pedido_confirmado["programado"] == "2026-10-06T21:00:00"


def test_hora_demasiado_pronto(cliente, agente_saas):
    cliente.error_programado = ErrorSaaS("rechazado", "La hora minima es 21:40", "SCHEDULE_TOO_SOON")
    texto = _programar(agente_saas, hora="21:10", dia="hoy")
    assert "21:40" in texto and agente_saas.programado is None and agente_saas._resumen_visto_en is None


def test_hora_con_el_local_cerrado_propone_la_siguiente_apertura(cliente, agente_saas):
    cliente.error_programado = ErrorSaaS("rechazado", "La pizzeria esta cerrada a la hora elegida", "SCHEDULE_OUT_OF_HOURS")
    texto = _programar(agente_saas, hora="05:00", dia="mañana")
    assert "cerrado a esa hora" in texto and "mañana a las 12:00" in texto


def test_hora_pasada_hoy(agente_saas):
    texto = _programar(agente_saas, hora="9:00", dia="hoy")   # son las 21:00
    assert "ya ha pasado" in texto and agente_saas.programado is None


def test_confirmar_exige_la_misma_hora_del_resumen(agente_saas):
    _programar(agente_saas)
    r = agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})   # se olvida de la hora
    assert "confirmar_pedido con hora y dia" in r and agente_saas.pedido_confirmado is None
    r = agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián", "hora": "22:00", "dia": "mañana"})
    assert "no coincide" in r and agente_saas.pedido_confirmado is None


def test_hora_sin_haber_leido_el_resumen_programado(agente_saas):
    _pedir(agente_saas)   # resumen leído para ya
    r = agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián", "hora": "21:30"})
    assert "no coincide" in r


def test_local_cerrado_solo_admite_pedidos_programados(cliente, carta_saas, monkeypatch):
    monkeypatch.setattr(carta_saas, "_ahora", lambda: datetime(2026, 10, 5, 5, 0, tzinfo=ZoneInfo("Europe/Madrid")))
    a = AgenteLocal(carta_saas)
    assert carta_saas.esta_abierto() is False
    a._agregar({"nombre": "Barbacoa", "talla": "individual"})
    decir(a, "una barbacoa", "para recoger", "me llamo Adrián")
    assert "solo se pueden dejar pedidos programados" in a._ejecutar_tool("ver_pedido", {"tipo_pedido": "recoger"})
    assert "solo se puede dejar programado" in a._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    a._ejecutar_tool("ver_pedido", {"tipo_pedido": "recoger", "hora": "13:00", "dia": "hoy"})
    decir(a, "sí, todo bien")
    r = a._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián", "hora": "13:00", "dia": "hoy"})
    assert r.startswith("Pedido registrado"), r
    assert cliente.pedidos[0][0]["scheduledFor"] == "2026-10-05T13:00:00"


# ── Saludo con el local cerrado ──

def _cerrado(carta_saas, monkeypatch):
    monkeypatch.setattr(carta_saas, "_ahora", lambda: datetime(2026, 10, 5, 5, 0, tzinfo=ZoneInfo("Europe/Madrid")))


def test_saludo_cerrado_ofrece_programar(carta_saas, monkeypatch):
    _cerrado(carta_saas, monkeypatch)
    a = AgenteLocal(carta_saas)
    saludo = a.saludo_inicial()
    assert "cerrados" in saludo and "programado" in saludo and "asistente virtual" in saludo
    assert "abrimos hoy a las 12:00" in saludo
    assert a.historial[-1]["content"] == saludo
    assert any("cerrados" in f for f in a.saludos_fijos())


def test_saludo_abierto_sigue_igual(agente_saas):
    assert "cerrados" not in agente_saas.saludo_inicial()


def test_saludo_cerrado_con_carta_json_solo_informa(carta, monkeypatch):
    monkeypatch.setattr(carta, "esta_abierto", lambda ahora=None: False)
    saludo = AgenteLocal(carta).saludo_inicial()
    assert "cerrados" in saludo and "no puedo tomar pedidos" in saludo and "programado" not in saludo


# ── Quitar y añadir ingredientes ──

def _quitables(cliente, carta_saas, cebolla=True, bacon=False):
    """La Barbacoa con la cebolla quitable y el bacon no (el backend ya distingue optional)."""
    ings = cliente.menu_["sections"][0]["products"][0]["ingredients"]
    ings[0]["optional"], ings[1]["optional"] = cebolla, bacon
    carta_saas.refrescar(forzar=True)


def test_no_deja_quitar_un_ingrediente_fijo(cliente, carta_saas):
    _quitables(cliente, carta_saas)
    item, error = carta_saas.resolver_item({"nombre": "Barbacoa", "talla": "individual", "sin": ["bacon"]})
    assert item is None and "no se puede pedir sin bacon" in error and "Cebolla" in error
    item, error = carta_saas.resolver_item({"nombre": "Barbacoa", "talla": "individual", "sin": ["cebolla"]})
    assert error is None and item["sin"] == ["cebolla"]


def test_si_el_backend_no_distingue_quitables_se_puede_quitar_todo(carta_saas):
    item, error = carta_saas.resolver_item({"nombre": "Barbacoa", "talla": "individual", "sin": ["bacon"]})
    assert error is None


def test_quitable_que_pasa_a_fijo_antes_de_confirmar(cliente, carta_saas):
    _quitables(cliente, carta_saas, bacon=True)
    item, _ = carta_saas.resolver_item({"nombre": "Barbacoa", "talla": "individual", "sin": ["bacon"]})
    _quitables(cliente, carta_saas, bacon=False)
    _, problemas = carta_saas.construir_pedido({"tipo_pedido": "recoger", "nombre_cliente": "A", "items": [item]})
    assert any("sin bacon" in p for p in problemas)


def test_extra_agotado_no_se_anade(carta_saas):
    item, error = carta_saas.resolver_item({"nombre": "Barbacoa", "talla": "individual", "extras": ["extra de bacon"]})
    assert item is None


def test_extras_por_producto_y_no_por_seccion(cliente, carta_saas):
    pizzas = cliente.menu_["sections"][0]["products"]
    pizzas[1] = {"id": 17, "name": "Margarita", "available": True, "basePrice": 8.0, "ingredients": [], "sizes": [],
                 "modifierGroups": [{"id": 3, "name": "Extras", "minSelect": 0, "maxSelect": 3, "required": False,
                                     "options": [{"id": 25, "name": "Extra de queso", "price": 2.0, "available": True},
                                                 {"id": 26, "name": "Extra de piña", "price": 1.0, "available": True}]}]}
    carta_saas.refrescar(forzar=True)
    item, error = carta_saas.resolver_item({"nombre": "Barbacoa", "talla": "individual", "extras": ["extra de piña"]})
    assert item is None and "Extras de Barbacoa: Extra de queso" in error   # la piña es de la Margarita
    item, error = carta_saas.resolver_item({"nombre": "Margarita", "extras": ["extra de queso"]})
    assert error is None and item["extras"][0]["precio"] == saas._precio(2.0)   # el de la Margarita, no el de la Barbacoa


def test_el_saas_rechaza_un_ingrediente_que_ya_no_se_puede_quitar(cliente, agente_saas):
    cliente.total_real = 9.5
    _pedir(agente_saas, sin=["bacon"])
    cliente.fallo_crear = ErrorSaaS("rechazado", "No se puede quitar bacon de 'Barbacoa'", "INGREDIENT_NOT_REMOVABLE")
    r = agente_saas._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert r.startswith("ERROR: pedido NO registrado") and "No se puede quitar bacon" in r and "sin ese cambio" in r
    assert agente_saas.pedido_confirmado is None
