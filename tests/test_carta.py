from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from carta import Carta, descripcion_item, precio_unitario, _precio_a_float, _euros

MADRID = ZoneInfo("Europe/Madrid")


def _fecha(dia: int, hora: int, minuto: int = 0) -> datetime:
    """Octubre de 2026: el 5 es lunes."""
    return datetime(2026, 10, dia, hora, minuto, tzinfo=MADRID)


# ── Precios ───────────────────────────────────────────────────────────────

def test_precio_y_euros():
    assert _precio_a_float("6,50€") == 6.5
    assert _euros(6.5) == "6,50€"


def test_resolver_item_basico(carta):
    r, err = carta.resolver_item({"nombre": "margarita", "talla": "Mediana", "cantidad": 2})
    assert err is None
    assert (r["nombre"], r["talla"], r["cantidad"], r["precio"]) == ("Margarita", "mediana", 2, "9,00€")


def test_resolver_item_precio_unico_ignora_talla(carta):
    r, err = carta.resolver_item({"nombre": "Coca-Cola", "talla": "grande"})
    assert err is None and r["talla"] == "único" and r["precio"] == "1,80€"


def test_resolver_item_talla_invalida(carta):
    r, err = carta.resolver_item({"nombre": "Margarita", "talla": "gigante"})
    assert r is None and "Tamaños disponibles" in err


def test_resolver_item_sin_talla_en_plato_con_varias(carta):
    r, err = carta.resolver_item({"nombre": "Margarita"})
    assert r is None and "Tamaños disponibles" in err
    assert "¿La quiere " in err and " o " in err and "talla" not in err.lower()   # pregunta lista para decir


def test_resolver_item_plato_inexistente(carta):
    r, err = carta.resolver_item({"nombre": "Sushi de dragón", "talla": "mediana"})
    assert r is None and "no encontrado" in err.lower()


def test_plato_no_disponible_no_se_vende(carta):
    r, err = carta.resolver_item({"nombre": "Agotada", "talla": "pequeña"})
    assert r is None


@pytest.mark.parametrize("cantidad", [-1, "x"])
def test_cantidad_invalida(carta, cantidad):
    r, err = carta.resolver_item({"nombre": "Margarita", "talla": "mediana", "cantidad": cantidad})
    assert r is None and "Cantidad" in err


def test_busqueda_fuzzy_tolera_errores_de_stt(carta):
    r, err = carta.resolver_item({"nombre": "margarida", "talla": "pequeña"})
    assert err is None and r["nombre"] == "Margarita"


# ── Extras, «sin» y mitad y mitad ─────────────────────────────────────────

def test_extra_con_precio_segun_talla(carta):
    r, err = carta.resolver_item({"nombre": "Margarita", "talla": "familiar", "extras": ["extra de queso"]})
    assert err is None
    assert r["extras"] == [{"nombre": "Extra de queso", "precio": "2,00€"}]
    assert precio_unitario(r) == pytest.approx(15.0)


def test_extra_dicho_al_reves(carta):
    r, err = carta.resolver_item({"nombre": "Margarita", "talla": "pequeña", "extras": ["queso extra"]})
    assert err is None and r["extras"][0]["nombre"] == "Extra de queso"


def test_extra_inexistente_da_error_con_alternativas(carta):
    r, err = carta.resolver_item({"nombre": "Margarita", "talla": "pequeña", "extras": ["trufa"]})
    assert r is None and "no disponible" in err.lower() and "Bacon" in err


def test_extra_no_aplicable_a_otra_categoria(carta):
    r, err = carta.resolver_item({"nombre": "Coca-Cola", "extras": ["bacon"]})
    assert r is None


def test_sin_ingrediente_no_cuesta(carta):
    r, err = carta.resolver_item({"nombre": "Verduras", "talla": "mediana", "sin": ["cebolla"]})
    assert err is None and r["sin"] == ["cebolla"] and precio_unitario(r) == 9.0
    assert "sin: cebolla" in descripcion_item(r)


def test_mitad_y_mitad_cobra_la_mas_cara(carta):
    r, err = carta.resolver_item({"nombre": "Margarita", "talla": "mediana", "mitad": "Barbacoa"})
    assert err is None and r["mitad"] == "Barbacoa" and r["precio"] == "9,50€"
    assert "mitad con Barbacoa" in descripcion_item(r)


def test_mitad_y_mitad_misma_categoria(carta):
    r, err = carta.resolver_item({"nombre": "Margarita", "talla": "mediana", "mitad": "Coca-Cola"})
    assert r is None and "misma categoría" in err


def test_mitad_y_mitad_desactivada(carta):
    carta.mitad_y_mitad = False
    r, err = carta.resolver_item({"nombre": "Margarita", "talla": "mediana", "mitad": "Barbacoa"})
    assert r is None and "no hace mitad" in err


def test_consultar_extras(carta):
    assert "Extra de queso" in carta.consultar_extras("Pizzas")
    assert "No hay extras" in carta.consultar_extras("Bebidas")


def test_carta_sin_extras():
    import json, os, tempfile
    from conftest import RUTA_CARTA
    datos = json.load(open(RUTA_CARTA, encoding="utf-8"))
    del datos["extras"]
    with tempfile.TemporaryDirectory() as d:
        ruta = os.path.join(d, "c.json")
        json.dump(datos, open(ruta, "w", encoding="utf-8"))
        c = Carta(ruta)
    assert not c.tiene_extras()
    assert "consultar_extras" not in [t["function"]["name"] for t in c.tools_para_ollama()]


# ── Totales ───────────────────────────────────────────────────────────────

def test_totales_recoger_y_domicilio(carta):
    items = [{"nombre": "Margarita", "talla": "mediana", "cantidad": 2},
             {"nombre": "Coca-Cola", "cantidad": 1}]
    assert carta.totales(items, "recoger")["total"] == pytest.approx(19.8)
    dom = carta.totales(items, "domicilio")
    assert dom["recargo"] == 1.5 and dom["total"] == pytest.approx(21.3)


def test_totales_con_extras(carta):
    items = [{"nombre": "Margarita", "talla": "mediana", "cantidad": 2, "extras": ["bacon"]}]
    assert carta.totales(items, "recoger")["total"] == pytest.approx((9.0 + 1.2) * 2)


def test_totales_reporta_errores(carta):
    t = carta.totales([{"nombre": "Margarita", "talla": "mediana"}, {"nombre": "Nada", "talla": "x"}])
    assert len(t["errores"]) == 1 and t["subtotal"] == 9.0


# ── Horario ───────────────────────────────────────────────────────────────

def test_abierto_en_tramo(carta):
    assert carta.esta_abierto(_fecha(5, 21)) is True       # lunes 21:00


def test_cerrado_fuera_de_tramo(carta):
    assert carta.esta_abierto(_fecha(5, 17)) is False      # lunes 17:00
    assert carta.esta_abierto(_fecha(5, 23, 0)) is False   # cierra a las 23:00 en punto


def test_tramo_que_pasa_de_medianoche(carta):
    assert carta.esta_abierto(_fecha(10, 23, 30)) is True  # sábado 23:30 (sábado cierra 01:00)
    assert carta.esta_abierto(_fecha(11, 0, 30)) is True   # domingo 00:30: tramo del sábado
    assert carta.esta_abierto(_fecha(11, 1, 30)) is False


def test_tramo_de_mediodia_el_domingo(carta):
    assert carta.esta_abierto(_fecha(11, 14)) is True
    assert carta.esta_abierto(_fecha(11, 17)) is False


def test_info_local_cerrado_indica_apertura(carta):
    txt = carta.info_local(_fecha(5, 17))
    assert "CERRADO" in txt and "hoy a las 20:00" in txt


def test_info_local_proxima_apertura_otro_dia(carta):
    txt = carta.info_local(_fecha(5, 23, 30))  # lunes tras cerrar
    assert "mañana a las 20:00" in txt


def test_info_local_incluye_recargo(carta):
    assert "1,50€" in carta.info_local(_fecha(5, 21))


# ── Búsqueda por ingrediente ──────────────────────────────────────────────

def test_ingrediente_con(carta):
    assert "Barbacoa" in carta.buscar_por_ingrediente(con="pollo")


def test_sin_carne_es_vegetariano(carta):
    res = carta.buscar_por_ingrediente(sin="carne", categoria="Pizzas")
    assert "Margarita" in res and "Verduras" in res and "Barbacoa" not in res


def test_ingrediente_sin_resultados(carta):
    assert carta.buscar_por_ingrediente(con="caviar").startswith("No hay")


# ── Validación de la carta ────────────────────────────────────────────────

def test_carta_invalida_falta_campo(tmp_path):
    ruta = tmp_path / "mala.json"
    ruta.write_text('{"restaurante": {}, "agente": {}, "carta": []}', encoding="utf-8")
    with pytest.raises(ValueError):
        Carta(str(ruta))


# ── Búsqueda en todas las secciones ───────────────────────────────────────

@pytest.fixture
def carta_secciones(tmp_path):
    """Carta con platos que llevan la sección en el nombre ("Hamburguesa Detroit", "Baguette Barbacoa")."""
    import json
    from conftest import RUTA_CARTA
    datos = json.load(open(RUTA_CARTA, encoding="utf-8"))
    datos["carta"] += [
        {"categoria": "Hamburguesas de Ternera", "platos": [
            {"nombre": "Hamburguesa Detroit", "precios": {"unico": "10,65€"}, "ingredientes": ["Beicon"]},
            {"nombre": "Hamburguesa Chicago", "precios": {"unico": "10,00€"}, "ingredientes": []}]},
        {"categoria": "Baguettes", "platos": [
            {"nombre": "Baguette Barbacoa", "precios": {"unico": "6,00€"}, "ingredientes": []},
            {"nombre": "Baguette Pollo", "precios": {"unico": "6,00€"}, "ingredientes": []}]},
        {"categoria": "Roscas", "platos": [
            {"nombre": "Rosca Pollo", "precios": {"unico": "9,00€"}, "ingredientes": []}]},
        {"categoria": "Ensaladas", "platos": [
            {"nombre": "Ensalada César", "precios": {"unico": "8,00€"}, "ingredientes": []}]},
    ]
    ruta = tmp_path / "c.json"
    ruta.write_text(json.dumps(datos), encoding="utf-8")
    return Carta(str(ruta))


def test_plato_sin_decir_la_seccion(carta_secciones):
    resuelto, error = carta_secciones.resolver_item({"nombre": "Detroit"})
    assert error is None and resuelto["nombre"] == "Hamburguesa Detroit"
    assert "Hamburguesa Detroit" in carta_secciones.buscar_plato("una detroit")
    assert "Hamburguesa Detroit" in carta_secciones.buscar_plato("detroi")  # error de escucha


def test_nombre_exacto_gana_pero_avisa_de_otras_secciones(carta_secciones):
    texto = carta_secciones.buscar_plato("Barbacoa")
    assert texto.startswith("Barbacoa") and "Baguette Barbacoa (Baguettes)" in texto


def test_talla_decide_la_seccion(carta_secciones):
    b = carta_secciones.busqueda("barbacoa", "mediana")
    assert b["plato"]["nombre"] == "Barbacoa" and not b["tambien"]


def test_seccion_dicha_manda(carta_secciones):
    assert carta_secciones.busqueda("baguette barbacoa")["plato"]["nombre"] == "Baguette Barbacoa"
    assert carta_secciones.busqueda("burger chicago")["plato"]["nombre"] == "Hamburguesa Chicago"
    assert carta_secciones.busqueda("pizza barbacoa")["plato"]["nombre"] == "Barbacoa"


def test_varios_platos_con_el_mismo_nombre_pregunta(carta_secciones):
    resuelto, error = carta_secciones.resolver_item({"nombre": "pollo"})
    assert resuelto is None and "Baguette Pollo" in error and "Rosca Pollo" in error and "cuál" in error


def test_no_esta_en_la_seccion_dicha(carta_secciones):
    texto = carta_secciones.buscar_plato("ensalada detroit")
    assert "En Ensaladas no hay" in texto and "Hamburguesa Detroit" in texto
    resuelto, _ = carta_secciones.resolver_item({"nombre": "ensalada detroit"})
    assert resuelto is None  # no se apunta otra cosa de otra sección


def test_nombre_de_seccion_no_es_plato(carta_secciones):
    texto = carta_secciones.buscar_plato("hamburguesas de ternera")
    assert "es una sección" in texto and "Hamburguesa Detroit" in texto


def test_inexistente_en_ninguna_seccion(carta_secciones):
    assert "ninguna sección" in carta_secciones.buscar_plato("Paella")


# ── Tipo de masa ──────────────────────────────────────────────────────────

@pytest.fixture
def carta_masas(carta):
    carta.masas, carta._categorias_masa = ["normal", "fina"], {"pizzas"}
    return carta


def test_masa_normal_por_defecto(carta_masas):
    for masa in (None, "", "normal", "masa normal"):
        resuelto, error = carta_masas.resolver_item({"nombre": "Margarita", "talla": "mediana", "masa": masa})
        assert error is None and resuelto["masa"] is None
        assert "masa" not in descripcion_item(resuelto)


def test_masa_fina_en_ticket_y_mismo_precio(carta_masas):
    resuelto, error = carta_masas.resolver_item({"nombre": "Margarita", "talla": "mediana", "masa": "masa fina"})
    assert error is None and resuelto["masa"] == "fina"
    assert descripcion_item(resuelto) == "Margarita (mediana), masa fina"
    normal, _ = carta_masas.resolver_item({"nombre": "Margarita", "talla": "mediana"})
    assert precio_unitario(resuelto) == precio_unitario(normal)


def test_masa_con_mitad_y_mitad(carta_masas):
    resuelto, error = carta_masas.resolver_item(
        {"nombre": "Margarita", "talla": "mediana", "mitad": "Barbacoa", "masa": "fina"})
    assert error is None and descripcion_item(resuelto) == "Margarita (mediana) mitad con Barbacoa, masa fina"


def test_masa_inexistente_o_plato_sin_masa(carta_masas):
    _, error = carta_masas.resolver_item({"nombre": "Margarita", "talla": "mediana", "masa": "gruesa"})
    assert "normal o fina" in error
    _, error = carta_masas.resolver_item({"nombre": "Coca-Cola", "masa": "fina"})
    assert "no tiene opción de masa" in error


def test_masa_en_tool_solo_si_la_carta_la_tiene(carta, carta_masas):
    agregar = next(t for t in carta_masas.tools_para_ollama() if t["function"]["name"] == "agregar_al_pedido")
    assert agregar["function"]["parameters"]["properties"]["masa"]["enum"] == ["normal", "fina"]


def test_carta_atracon_tiene_mitades_y_masas():
    import os
    from conftest import RAIZ
    c = Carta(os.path.join(RAIZ, "cartas", "atracon.json"))
    assert c.mitad_y_mitad and c.masas == ["normal", "fina"]
    resuelto, error = c.resolver_item({"nombre": "Barbacoa", "talla": "mediana", "masa": "fina"})
    assert error is None and resuelto["masa"] == "fina"
    assert c.masas_de(c._buscar_plato_obj("Hamburguesa Detroit")) == []
