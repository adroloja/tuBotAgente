"""Lógica del agente que no depende del modelo: carrito, validaciones de confirmar_pedido y detección de aceptación."""
import pytest

import agent_local as al
from conftest import decir


# ── Detección de aceptación / correcciones ────────────────────────────────

@pytest.mark.parametrize("texto", ["sí", "Sí, todo bien", "vale", "Perfecto, gracias", "eso es", "Claro que sí"])
def test_aceptacion_limpia(texto):
    assert al._es_aceptacion(texto)


@pytest.mark.parametrize("texto", [
    "sí, pero quita la bebida",
    "vale, y ponme también una ensalada",
    "no, espera",
    "sí, un momento",
    "no",
    "bueno... ¿cuánto era?",
    "sí, aunque la verdad es que me lo estoy pensando y no sé si pedir otra cosa más",
    "",
])
def test_no_es_aceptacion(texto):
    assert not al._es_aceptacion(texto)


def test_ultimo_tipo_gana_el_ultimo_cambio():
    assert al._ultimo_tipo("quiero a domicilio") == "domicilio"
    assert al._ultimo_tipo("a domicilio... no, mejor lo recojo en el local") == "recoger"
    assert al._ultimo_tipo("una pizza") is None
    assert al._ultimo_tipo("para llevar") == "recoger"  # en España: recoger en el local


def test_ultimo_pago():
    assert al._ultimo_pago("efectivo", "pago en efectivo")
    assert not al._ultimo_pago("tarjeta", "pago en efectivo")
    assert al._ultimo_pago("tarjeta", "efectivo... no, mejor con tarjeta")
    assert not al._ultimo_pago("efectivo", "nada")


def test_direccion_dicha():
    texto = al._sin_acentos("vivo en la calle mayor numero 12 de loja")
    assert al._direccion_dicha("Calle Mayor 12, Loja", texto)
    assert al._direccion_dicha("calle maior 12", texto)  # error de STT
    assert not al._direccion_dicha("Avenida de Andalucía 5", texto)


def test_nombre_dicho_tolera_stt():
    assert al._nombre_dicho("Adrián", "me llamo adrian")
    assert not al._nombre_dicho("Carlos", "me llamo adrian")


# ── Carrito ───────────────────────────────────────────────────────────────

def test_agregar_suma_cantidades_iguales(agente):
    agente._agregar({"nombre": "Margarita", "talla": "mediana"})
    agente._agregar({"nombre": "Margarita", "talla": "mediana", "cantidad": 2})
    assert len(agente.carrito) == 1 and agente.carrito[0]["cantidad"] == 3


def test_agregar_no_mezcla_tallas_ni_extras(agente):
    agente._agregar({"nombre": "Margarita", "talla": "mediana"})
    agente._agregar({"nombre": "Margarita", "talla": "familiar"})
    agente._agregar({"nombre": "Margarita", "talla": "mediana", "extras": ["bacon"]})
    agente._agregar({"nombre": "Margarita", "talla": "mediana", "sin": "tomate"})
    assert len(agente.carrito) == 4


def test_agregar_acepta_extras_como_texto(agente):
    res = agente._agregar({"nombre": "Margarita", "talla": "mediana", "extras": "extra de queso, bacon"})
    assert "Añadido" in res and len(agente.carrito[0]["extras"]) == 2


def test_agregar_error_no_toca_el_carrito(agente):
    res = agente._agregar({"nombre": "Margarita", "talla": "enorme"})
    assert res.startswith("NO añadido") and agente.carrito == []


def test_agregar_avisa_si_cambia_el_plato(agente):
    res = agente._agregar({"nombre": "Margaritas", "talla": "mediana"})  # casi igual: sin aviso
    assert "OJO" not in res
    res = agente._agregar({"nombre": "Barbac", "talla": "mediana"})
    assert "Barbacoa" in res


def test_quitar_todo_o_unidades(agente):
    agente._agregar({"nombre": "Margarita", "talla": "mediana", "cantidad": 3})
    agente._quitar({"nombre": "Margarita", "cantidad": 1})
    assert agente.carrito[0]["cantidad"] == 2
    agente._quitar({"nombre": "Margarita"})
    assert agente.carrito == []


def test_quitar_ambiguo_pide_talla(agente):
    agente._agregar({"nombre": "Margarita", "talla": "mediana"})
    agente._agregar({"nombre": "Margarita", "talla": "familiar"})
    res = agente._quitar({"nombre": "Margarita"})
    assert "Hay varios" in res and len(agente.carrito) == 2
    agente._quitar({"nombre": "Margarita", "talla": "familiar"})
    assert len(agente.carrito) == 1


def test_quitar_inexistente(agente):
    assert "no está en el pedido" in agente._quitar({"nombre": "Margarita"})


def test_modificar_pedido_invalida_el_resumen(agente):
    decir(agente, "una margarita")
    agente._agregar({"nombre": "Margarita", "talla": "mediana"})
    agente._ejecutar_tool("ver_pedido", {"tipo_pedido": "recoger"})
    assert agente._resumen_visto_en is not None
    agente._agregar({"nombre": "Coca-Cola"})
    assert agente._resumen_visto_en is None


# ── confirmar_pedido ──────────────────────────────────────────────────────

def _pedido_listo_recoger(agente):
    decir(agente, "quiero una margarita mediana", "la recojo en el local", "me llamo Adrián")
    agente._agregar({"nombre": "Margarita", "talla": "mediana"})
    agente._ejecutar_tool("ver_pedido", {"tipo_pedido": "recoger"})


def test_confirmar_recoger_ok(agente):
    _pedido_listo_recoger(agente)
    decir(agente, "sí, todo bien")
    res = agente._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert res.startswith("Pedido registrado"), res
    p = agente.pedido_confirmado
    assert p["total"] == 9.0 and p["forma_pago"] is None and p["direccion"] is None
    assert p["items"][0]["precio_unitario"] == 9.0


def test_confirmar_exige_resumen_aceptado(agente):
    _pedido_listo_recoger(agente)
    res = agente._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert res.startswith("ERROR") and "no ha aceptado" in res
    assert agente.pedido_confirmado is None


def test_confirmar_rechaza_si_acepta_con_reservas(agente):
    _pedido_listo_recoger(agente)
    decir(agente, "sí, pero quita la bebida")
    res = agente._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert res.startswith("ERROR") and agente.pedido_confirmado is None


def test_confirmar_rechaza_si_corrige_despues_del_si(agente):
    _pedido_listo_recoger(agente)
    decir(agente, "sí", "espera, cambia la pizza")
    res = agente._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert res.startswith("ERROR")


def test_confirmar_sin_haber_leido_resumen(agente):
    decir(agente, "una margarita", "la recojo", "me llamo Adrián", "sí")
    agente._agregar({"nombre": "Margarita", "talla": "mediana"})
    res = agente._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert "ver_pedido" in res


def test_confirmar_pedido_vacio(agente):
    decir(agente, "la recojo", "me llamo Adrián", "sí")
    res = agente._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert "vacío" in res


def test_confirmar_no_acepta_nombre_inventado(agente):
    _pedido_listo_recoger(agente)
    decir(agente, "sí")
    res = agente._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Pedro"})
    assert "no ha dicho el nombre" in res
    res = agente._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "cliente"})
    assert "todavía no ha dicho su nombre" in res


def test_confirmar_tipo_no_dicho_o_contradictorio(agente):
    decir(agente, "una margarita", "me llamo Adrián")
    agente._agregar({"nombre": "Margarita", "talla": "mediana"})
    agente._ejecutar_tool("ver_pedido", {})
    decir(agente, "sí")
    assert "no ha dicho si es para recoger" in agente._registrar_pedido(
        {"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    decir(agente, "ah, a domicilio")
    res = agente._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert "pidió 'domicilio'" in res


def test_confirmar_cambio_de_idea_recoger_tras_domicilio(agente):
    decir(agente, "una margarita", "a domicilio", "mejor lo recojo yo", "me llamo Adrián")
    agente._agregar({"nombre": "Margarita", "talla": "mediana"})
    agente._ejecutar_tool("ver_pedido", {"tipo_pedido": "recoger"})
    decir(agente, "sí")
    res = agente._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert res.startswith("Pedido registrado")


def test_confirmar_cerrado_no_registra(agente, monkeypatch):
    _pedido_listo_recoger(agente)
    decir(agente, "sí")
    monkeypatch.setattr(agente._carta, "esta_abierto", lambda *a, **k: False)
    assert "cerrado" in agente._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})


# ── Domicilio: dirección y forma de pago ──────────────────────────────────

def _pedido_listo_domicilio(agente, *, pago_dicho="pago en efectivo"):
    decir(agente, "quiero una margarita mediana", "a domicilio por favor", "me llamo Adrián",
          "vivo en la calle mayor número 12", pago_dicho)
    agente._agregar({"nombre": "Margarita", "talla": "mediana"})
    agente._ejecutar_tool("ver_pedido", {"tipo_pedido": "domicilio"})
    decir(agente, "sí, todo bien")


DOM = {"tipo_pedido": "domicilio", "nombre_cliente": "Adrián", "direccion": "Calle Mayor 12"}


def test_domicilio_ok_con_pago_y_recargo(agente):
    _pedido_listo_domicilio(agente)
    res = agente._registrar_pedido({**DOM, "forma_pago": "efectivo", "paga_con": 20})
    assert res.startswith("Pedido registrado"), res
    p = agente.pedido_confirmado
    assert p["total"] == 10.5 and p["recargo_domicilio"] == 1.5
    assert p["forma_pago"] == "efectivo" and p["paga_con"] == 20.0


def test_domicilio_exige_forma_de_pago(agente):
    _pedido_listo_domicilio(agente)
    res = agente._registrar_pedido(DOM)
    assert "falta la forma de pago" in res and agente.pedido_confirmado is None


def test_domicilio_pago_no_admitido(agente):
    _pedido_listo_domicilio(agente)
    assert "no admitida" in agente._registrar_pedido({**DOM, "forma_pago": "bitcoin"})


def test_domicilio_pago_inventado_por_el_modelo(agente):
    _pedido_listo_domicilio(agente, pago_dicho="pago en efectivo")
    res = agente._registrar_pedido({**DOM, "forma_pago": "tarjeta"})
    assert "no ha dicho que pague con tarjeta" in res


def test_domicilio_pago_cambia_de_idea(agente):
    _pedido_listo_domicilio(agente, pago_dicho="en efectivo... no, mejor con tarjeta")
    assert agente._registrar_pedido({**DOM, "forma_pago": "tarjeta"}).startswith("Pedido registrado")


def test_domicilio_paga_con_menos_del_total(agente):
    _pedido_listo_domicilio(agente)
    res = agente._registrar_pedido({**DOM, "forma_pago": "efectivo", "paga_con": 5})
    assert "pero el total es" in res and agente.pedido_confirmado is None


def test_domicilio_exige_direccion(agente):
    _pedido_listo_domicilio(agente)
    res = agente._registrar_pedido({"tipo_pedido": "domicilio", "nombre_cliente": "Adrián", "forma_pago": "efectivo"})
    assert "falta la dirección" in res


def test_domicilio_direccion_inventada(agente):
    _pedido_listo_domicilio(agente)
    res = agente._registrar_pedido({**DOM, "direccion": "Avenida de Andalucía 5", "forma_pago": "efectivo"})
    assert "no ha dicho la dirección" in res


def test_recoger_ignora_forma_de_pago(agente):
    _pedido_listo_recoger(agente)
    decir(agente, "sí")
    agente._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián", "forma_pago": "tarjeta"})
    assert agente.pedido_confirmado["forma_pago"] is None


def test_pedido_con_extras_en_el_total_y_la_cocina(agente):
    decir(agente, "una margarita con extra de queso y sin tomate", "la recojo", "me llamo Adrián")
    agente._agregar({"nombre": "Margarita", "talla": "mediana", "extras": ["extra de queso"], "sin": ["tomate"]})
    agente._ejecutar_tool("ver_pedido", {"tipo_pedido": "recoger"})
    decir(agente, "vale")
    agente._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    p = agente.pedido_confirmado
    assert p["total"] == 10.5 and p["items"][0]["precio_unitario"] == 10.5
    assert p["items"][0]["sin"] == ["tomate"]


# ── Prompt sin datos de un local concreto ─────────────────────────────────

def test_prompt_usa_los_datos_de_la_carta(agente):
    p = agente._system_prompt
    assert "Eres Lola de Pizzería Prueba" in p
    assert "Aroca" not in p and "María" not in p
    assert "¿Pagas en efectivo o tarjeta?" in p
    assert "consultar_extras" in p and "mitad_con" in p


@pytest.mark.parametrize("hora,esperado", [(8, "Buenos días"), (16, "Buenas tardes"), (22, "Buenas noches"), (3, "Buenas noches")])
def test_saludo_segun_hora(hora, esperado):
    from datetime import datetime
    assert al._saludo_horario(datetime(2026, 10, 5, hora)) == esperado


# ── Limpieza de texto / frases ────────────────────────────────────────────

def test_limpiar_quita_markdown_y_think():
    assert al._limpiar("<think>x</think>**Hola** qué tal\n- uno") == "Hola qué tal\nuno"


def test_divisor_de_frases_no_parte_decimales():
    d = al._DivisorFrases()
    frases = d.add("La barbacoa cuesta 6.50 euros. ¿Algo")
    frases += d.add(" más? ") + d.flush()
    assert frases == ["La barbacoa cuesta 6.50 euros.", "¿Algo más?"]


def test_divisor_une_frases_muy_cortas():
    d = al._DivisorFrases()
    assert d.add("¡Claro! Te pongo una margarita ahora mismo. ") == ["¡Claro! Te pongo una margarita ahora mismo."]


def test_despedida():
    assert al.es_despedida("Pues hasta luego, que aproveche")
    assert not al.es_despedida("¿Algo más?")


# ── Local cerrado: el modelo no puede decir que ha anotado o confirmado nada ──

@pytest.mark.parametrize("frase", [
    "Listo, Adrián. Tu pedido está confirmado.",
    "Anotado, una Coca-Cola de 3 euros.",
    "¿Quieres que te lo apunte para cuando abramos?",
    "Marchando una margarita.",
])
def test_cerrado_sustituye_falsas_confirmaciones(agente, frase):
    agente._aviso_cerrado_dado = False
    r = agente._sin_mentiras_si_cerrado(frase, cerrado=True)
    assert "cerrados" in r and "confirmado" not in r
    assert agente._sin_mentiras_si_cerrado(frase, cerrado=True) == ""  # solo una vez por turno


def test_cerrado_deja_pasar_frases_normales(agente):
    for frase in ["Abrimos hoy a las ocho de la tarde.", "Ahora mismo estamos cerrados."]:
        assert agente._sin_mentiras_si_cerrado(frase, cerrado=True) == frase


def test_abierto_no_filtra_nada(agente):
    assert agente._sin_mentiras_si_cerrado("Pedido confirmado.", cerrado=False) == "Pedido confirmado."


# ── Aceptación del resumen: caso real de una llamada que no conseguía confirmar ──

@pytest.mark.parametrize("texto", ["Sí, correcto.", "Sí, sí, todo está bien.", "Está confirmado.", "Sí, confirme el pedido.",
                                   "Ok.", "Sí, el pedido está bien.", "Sí, no hay problema."])
def test_aceptaciones_reales(texto):
    assert al._es_aceptacion(texto)


def test_confirma_aunque_la_primera_respuesta_tras_el_resumen_no_sea_un_si(agente):
    """Tras el resumen el cliente dijo 'Con la Coca-Cola.' (ruido/charla) y luego 'Sí': debe valer."""
    _pedido_listo_recoger(agente)
    decir(agente, "Con la Coca-Cola.", "Una pregunta.", "Sí, correcto.")
    assert agente._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"}).startswith("Pedido registrado")


def test_si_seguido_de_charla_neutra_sigue_valiendo(agente):
    _pedido_listo_recoger(agente)
    decir(agente, "Sí", "Gracias")
    assert agente._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"}).startswith("Pedido registrado")


def test_si_seguido_de_no_no_vale(agente):
    _pedido_listo_recoger(agente)
    decir(agente, "Sí", "No, espera")
    assert agente._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"}).startswith("ERROR")


@pytest.mark.parametrize("saludo,esperado", [
    ("Buenas tardes, Pizzería Prueba. ¿Qué le pongo?", "Buenas tardes, Pizzería Prueba. Soy su asistente virtual. ¿Qué le pongo?"),
    ("Hola, soy Lola, la asistente virtual. ¿Qué le pongo?", "Hola, soy Lola, la asistente virtual. ¿Qué le pongo?"),
    ("Buenas tardes, Pizzería Prueba.", "Buenas tardes, Pizzería Prueba. Soy su asistente virtual."),
])
def test_saludo_dice_asistente_virtual(saludo, esperado):
    assert al.AgenteLocal._con_asistente(saludo) == esperado


@pytest.mark.parametrize("dicho, esperado", [
    ("¿Qué talla quiere?", "¿Qué tamaño quiere?"),
    ("¿La quiere en talla mediana?", "¿La quiere en tamaño mediana?"),
    ("Tenemos la talla pequeña y la grande.", "Tenemos el tamaño pequeña y la grande."),
    ("Las tallas son pequeña y mediana.", "Los tamaños son pequeña y mediana."),
    ("Talla mediana, perfecto.", "Tamaño mediana, perfecto."),
    ("¿De qué tallas la tenéis?", "¿De qué tamaños la tenéis?"),
    ("Una pizza mediana, ¿algo más?", "Una pizza mediana, ¿algo más?"),
])
def test_nunca_dice_talla(dicho, esperado):
    assert al._limpiar(dicho) == esperado


def test_muletilla_nunca_se_repite_dos_veces_seguidas(agente):
    for opciones in (al._MULETILLAS_PLATOS, al._MULETILLAS["quitar_del_pedido"], al._MULETILLAS_CONSULTA):
        dichas = [agente._elegir_muletilla(opciones) for _ in range(60)]
        assert all(a != b for a, b in zip(dichas, dichas[1:]))
        assert set(dichas) == set(opciones)   # y las usa todas
    # Tampoco al cambiar de lista, si hay otra donde elegir; con una sola opción no queda más remedio
    assert agente._elegir_muletilla(["A.", "B."]) != agente._elegir_muletilla(["A.", "B."])
    assert [agente._elegir_muletilla(["Única."]) for _ in range(2)] == ["Única.", "Única."]


def test_saludo_fijo_no_llama_al_modelo(agente, monkeypatch):
    import config
    import llm

    def prohibido(*a, **k):
        raise AssertionError("con SALUDO_FIJO no se debe llamar al modelo")

    monkeypatch.setattr(config, "SALUDO_FIJO", True)
    monkeypatch.setattr(llm, "chat_once", prohibido)
    saludo = agente.saludo_inicial()
    assert saludo in agente.saludos_fijos() and saludo.startswith("Buenas noches")   # el agente de prueba vive a las 21:00
    assert "asistente virtual" in saludo and agente.historial == [{"role": "assistant", "content": saludo}]
    assert len(set(agente.saludos_fijos()[:3])) == 3   # + 3 de local cerrado (si la carta tiene horario)


def test_agregar_plato_dicho_sin_seccion(tmp_path):
    import json
    from conftest import RUTA_CARTA
    from carta import Carta
    from agent_local import AgenteLocal
    datos = json.load(open(RUTA_CARTA, encoding="utf-8"))
    datos["carta"].append({"categoria": "Hamburguesas", "platos": [
        {"nombre": "Hamburguesa Detroit", "precios": {"unico": "10,65€"}, "ingredientes": ["Beicon"]}]})
    ruta = tmp_path / "c.json"
    ruta.write_text(json.dumps(datos), encoding="utf-8")
    a = AgenteLocal(Carta(str(ruta)))
    a.historial = [{"role": "user", "content": "hola"}] * 2
    assert "Hamburguesa Detroit" in a._pre_fetch_datos("quería una Detroit")
    texto = a._agregar({"nombre": "Detroit"})
    assert texto.startswith("Añadido: 1x Hamburguesa Detroit") and "OJO" not in texto
    # Lo que va tras "con"/"de" es un ingrediente: no se busca como nombre de plato
    assert "Detroit" not in (a._pre_fetch_datos("una pizza con detroit") or "")


def test_misma_pizza_con_distinta_masa_son_lineas_distintas(agente):
    agente._carta.masas, agente._carta._categorias_masa = ["normal", "fina"], {"pizzas"}
    agente._agregar({"nombre": "Margarita", "talla": "mediana"})
    agente._agregar({"nombre": "Margarita", "talla": "mediana", "masa": "fina"})
    agente._agregar({"nombre": "Margarita", "talla": "mediana"})
    assert [(i["masa"], i["cantidad"]) for i in agente.carrito] == [(None, 2), ("fina", 1)]


def test_tipo_recoger_con_solo_local(agente):
    decir(agente, "una margarita", "me llamo Adrián", "local")
    agente._agregar({"nombre": "Margarita", "talla": "mediana"})
    agente._ejecutar_tool("ver_pedido", {"tipo_pedido": "recoger"})
    decir(agente, "sí")
    res = agente._registrar_pedido({"tipo_pedido": "recoger", "nombre_cliente": "Adrián"})
    assert res.startswith("Pedido registrado")
