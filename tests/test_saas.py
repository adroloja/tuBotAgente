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

    def presupuesto(self, cuerpo):
        return {} if self.total_real is None else {"total": self.total_real}   # sin total: no hay nada que comparar

    def crear_pedido(self, cuerpo, clave):
        self._caida()
        if self.fallo_crear and self.fallos_seguidos != 0:
            self.fallos_seguidos -= 1   # None/-1 = falla siempre; N = falla N veces y luego funciona
            raise self.fallo_crear
        self.pedidos.append((cuerpo, clave))
        return {"code": "ABC123", "orderNumber": 42, "total": 11.5}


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
    assert agente_saas.pedido_confirmado["saas"] == {"estado": "enviado", "codigo": "ABC123", "numero": 42}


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
