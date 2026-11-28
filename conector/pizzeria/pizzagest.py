"""Mete un pedido en PizzaGest: pulsa Teléfono, escribe el teléfono, elige Domicilio/Recoger y teclea los códigos.

Requiere haber ejecutado antes calibrar.py (genera config.json, junto a este fichero).
Prueba suelta (sin servidor ni cola):  py -3.14-32 pizzagest.py 332233 PMPR LCC

Tres tipos de fallo, porque el conector hace cosas distintas con cada uno:
  NoListo        PizzaGest no está libre (alguien lo usa, otra pantalla abierta...). No se ha tocado nada:
                 el pedido sigue en cola y se reintenta en unos segundos.
  ErrorPedido    el pedido no se puede meter (falta configurar algo, código raro). No se ha tocado nada.
  ErrorConector  falló después de empezar a tocar PizzaGest: el pedido puede estar a medias y lo tiene que
                 revisar una persona. No se reintenta (podría duplicarse).
"""
import json
import re
import time
from pathlib import Path

from pywinauto import Application, keyboard

DIR = Path(__file__).resolve().parent
TITULO_APP = "PizzaGest [Servidor]"
TIMEOUT = 15  # segundos máximos esperando cada pantalla
PAUSA_PRODUCTO = 0.5  # tras el ENTER de cada producto

# Pantallas modales de PizzaGest: si alguna está visible, alguien está usando el programa
DIALOGOS = ["Tf_ins_clientes_tactil", "TF_ofertas_aplicables", "TF_Teclado", "Tf_TOTAL_DOMICILIO",
            "Tf_ELEGIR_EMPLEADO", "Tf_cobrar_recoger", "Tf_buscar_pedido", "TF_login",
            "Tf_detalle_pedido", "Tf_ELEGIR_TICKET", "TF_mostrar_pedido", "Tf_autor_f_pago"]


class ErrorConector(Exception):
    pass


class NoListo(Exception):
    pass


class ErrorPedido(Exception):
    pass


def cargar_config() -> dict:
    ruta = DIR / "config.json"
    if not ruta.exists():
        raise ErrorPedido(f"Falta {ruta}: ejecuta calibrar.py")
    return json.loads(ruta.read_text(encoding="utf-8"))


def conectar():
    try:
        app = Application(backend="win32").connect(title=TITULO_APP)
    except Exception as exc:
        raise NoListo(f"PizzaGest no está abierto ({type(exc).__name__})")
    main = app.window(class_name="Tf_pizzagest")
    if not main.exists() or not main.is_visible():
        raise NoListo("PizzaGest no está visible (minimizado o cerrado)")
    return app, main


def pantalla_activa(app):
    """Devuelve la clase de la ventana modal visible, o None si solo está la principal."""
    for clase in DIALOGOS:
        w = app.window(class_name=clase)
        if w.exists() and w.is_visible():
            return clase
    return None


def comprobar_libre(app, main, cfg):
    """Lanza NoListo si PizzaGest no está en la pantalla de Pedidos sin nada abierto."""
    r = main.rectangle()
    if (r.width(), r.height()) != (cfg["ventana_ancho"], cfg["ventana_alto"]):
        raise NoListo("La ventana no tiene el tamaño calibrado (¿no está maximizada?)")
    otra = pantalla_activa(app)
    if otra:
        raise NoListo(f"Hay una pantalla abierta ({otra}): alguien está usando PizzaGest")
    # Las ventanas MDI de Delphi existen siempre aunque no estén delante, así que
    # la pantalla activa se sabe por el título de la principal: "... - [Pedidos]"
    titulo = main.window_text()
    if not titulo.endswith("[Pedidos]"):
        raise NoListo(f"No está en la pantalla de Pedidos (título: {titulo!r})")


def esperar(condicion, descripcion, timeout=TIMEOUT):
    fin = time.time() + timeout
    while time.time() < fin:
        if condicion():
            return
        time.sleep(0.2)
    raise ErrorConector(f"Timeout esperando: {descripcion}")


def en_primer_plano(main) -> bool:
    import win32gui
    return win32gui.GetForegroundWindow() == main.handle


def abrir_insertar_pedido(app, main, cfg, telefono: str, tipo: str) -> str:
    """Pulsa Teléfono, escribe el teléfono y entra en Insertar Pedido (Domicilio o Recoger).
    Devuelve "pedido" o "cliente_nuevo". A partir del primer clic, los fallos son ErrorConector."""
    main.set_focus()
    main.click_input(coords=(cfg["telefono_dx"], cfg["telefono_dy"]), absolute=False)

    # 1) Al pulsar Teléfono sale el teclado en pantalla "Teléfono/Código del cliente" (clase TF_Teclado)
    teclado = app.window(class_name="TF_Teclado")
    esperar(lambda: teclado.exists() and teclado.is_visible(), "teclado 'Teléfono/Código del cliente'")
    time.sleep(0.3)

    # 2) Poner el foco en el campo de texto del teclado y escribir el teléfono
    campo = buscar_campo_texto(teclado)
    campo.click_input()
    time.sleep(0.2)
    escribir(telefono)
    tecla("{ENTER}")

    # 3) Sale la ficha del cliente (Domicilio / Recoger): esperar a que se cierre el teclado y elegir
    esperar(lambda: not teclado.is_visible(), "cierre del teclado")
    time.sleep(1.0)  # dar tiempo a que se pinte la ficha del cliente
    boton = "domicilio" if tipo == "domicilio" else "recoger"
    main.click_input(coords=(cfg[f"{boton}_dx"], cfg[f"{boton}_dy"]), absolute=False)

    # 4) Esperar a que se abra Insertar Pedido o, si el cliente no existe, la ficha de cliente
    cliente = app.window(class_name="Tf_ins_clientes_tactil")
    esperar(lambda: "[Insertar Pedido]" in main.window_text()
                    or (cliente.exists() and cliente.is_visible()),
            "Insertar Pedido o ficha de cliente")

    if cliente.exists() and cliente.is_visible():
        return "cliente_nuevo"

    # Esperar (sin fallar) a que desaparezca el panel "Espere un momento..."
    ins = main.child_window(class_name="Tf_ins_pedidos_tactil")
    espera = ins.child_window(title="Espere un momento...", class_name="TPanel")
    try:
        esperar(lambda: not (espera.exists() and espera.is_visible()), "fin de 'Espere un momento'", timeout=5)
    except ErrorConector:
        pass
    time.sleep(0.5)
    return "pedido"


def introducir_pedido(pedido: dict) -> None:
    """Mete el pedido completo en PizzaGest. Lanza NoListo, ErrorPedido o ErrorConector (ver arriba)."""
    cfg = cargar_config()
    tipo = pedido.get("tipo")
    telefono = (pedido.get("cliente") or {}).get("telefono") or ""
    lineas = pedido.get("lineas") or []

    # Comprobaciones antes de tocar nada
    if tipo not in ("domicilio", "recoger"):
        raise ErrorPedido(f"tipo de pedido desconocido: {tipo!r}")
    if f"{tipo}_dx" not in cfg:
        raise ErrorPedido(f"config.json no tiene la posición del botón {tipo} ({tipo}_dx/{tipo}_dy): recalibra")
    if not re.fullmatch(r"\d{3,15}", telefono):
        raise ErrorPedido(f"teléfono no válido: {telefono!r}")
    if not lineas:
        raise ErrorPedido("pedido sin productos")
    for l in lineas:
        if not re.fullmatch(r"[A-Za-z0-9]+", l.get("codigo") or ""):
            raise ErrorPedido(f"código que no se puede teclear: {l.get('codigo')!r}")
        if not 1 <= int(l.get("cantidad") or 0) <= 50:
            raise ErrorPedido(f"cantidad rara en {l.get('codigo')}: {l.get('cantidad')!r}")

    app, main = conectar()
    comprobar_libre(app, main, cfg)

    # Desde aquí PizzaGest ya se ha tocado: cualquier fallo es ErrorConector (a revisar)
    try:
        resultado = abrir_insertar_pedido(app, main, cfg, telefono, tipo)
        if resultado == "cliente_nuevo":
            raise ErrorConector("Cliente nuevo: se ha quedado abierta su ficha. Dalo de alta y mete el pedido a mano")

        # Clic en una zona "neutra" calibrada para que la pantalla de pedido tenga el foco del teclado
        main.set_focus()
        time.sleep(0.3)
        if "foco_dx" in cfg:
            main.click_input(coords=(cfg["foco_dx"], cfg["foco_dy"]), absolute=False)
            time.sleep(0.3)

        for l in lineas:
            for _ in range(int(l["cantidad"])):
                # Antes de cada producto: que nadie haya cambiado de ventana ni haya salido otra pantalla
                if not en_primer_plano(main):
                    raise ErrorConector(f"PizzaGest perdió el foco antes de meter {l['descripcion']}")
                otra = pantalla_activa(app)
                if otra:
                    raise ErrorConector(f"Salió la pantalla {otra} antes de meter {l['descripcion']}")
                pulsar(l["codigo"].lower())
                for _ in range(enters_producto(l)):
                    tecla("{ENTER}")
                    time.sleep(PAUSA_PRODUCTO)

        if not en_primer_plano(main):
            raise ErrorConector("PizzaGest perdió el foco antes de finalizar el pedido")
        tecla("{END}")         # tecla Fin: finalizar el pedido y abrir pagar
        time.sleep(3)
        tecla("{ENTER}")
        time.sleep(1)
        tecla("{ENTER}")

        # Comprobar que se ha cerrado la pantalla del pedido (si no, algo pidió más datos)
        esperar(lambda: "[Insertar Pedido]" not in main.window_text(), "cierre de Insertar Pedido", timeout=10)
    except ErrorConector:
        raise
    except Exception as exc:
        raise ErrorConector(f"{type(exc).__name__}: {exc}") from exc


def enters_producto(linea) -> int:
    """ENTER tras teclear el código: 2 en las pizzas (sale la pantalla emergente de ingredientes), 1 en el resto
    (bebidas...). Orden: campo "enters" de la línea; si no, el Grupo del CSV de códigos; si no, código que empieza por P."""
    if linea.get("enters"):
        return int(linea["enters"])
    codigo = linea["codigo"].upper()
    global _GRUPOS
    if _GRUPOS is None:
        _GRUPOS = {}
        csv = DIR.parent.parent / "codigos" / "carta_completa_atracon.csv"
        if csv.exists():
            for fila in csv.read_text(encoding="utf-8-sig").splitlines()[1:]:
                c = fila.split(";")
                if len(c) > 9:
                    _GRUPOS[c[0].upper()] = c[9]
    if codigo in _GRUPOS:
        return 2 if _GRUPOS[codigo] == "Pizzas" else 1
    return 2 if codigo.startswith("P") else 1


_GRUPOS = None


def buscar_campo_texto(ventana):
    """Devuelve el primer campo de texto visible de la ventana (TEdit, TMaskEdit...)."""
    for c in ventana.descendants():
        if "Edit" in c.class_name() and c.is_visible():
            return c
    clases = sorted({c.class_name() for c in ventana.descendants()})
    raise ErrorConector(f"No encuentro el campo de texto. Clases en la ventana: {clases}")


def escribir(texto):
    """Escribe texto literal (escapa los caracteres especiales de send_keys)."""
    especiales = "{}+^%~()"
    seguro = "".join("{" + c + "}" if c in especiales else c for c in texto)
    keyboard.send_keys(seguro, with_spaces=True, pause=0.03)


def pulsar(letras, pausa=0.08):
    """Pulsa teclas físicas (código de tecla + scan code), como un teclado real.
    pywinauto envía las letras como caracteres Unicode (VK_PACKET) y PizzaGest
    no las reconoce como atajos; esto sí. Solo letras y números ASCII (ñ y tildes no tienen tecla)."""
    import win32api
    import win32con
    for ch in letras:
        res = win32api.VkKeyScan(ch)
        if res == -1 or res & 0xFF == 0xFF:
            raise ErrorConector(f"No hay tecla para {ch!r}")
        vk = res & 0xFF
        shift = (res >> 8) & 1
        scan = win32api.MapVirtualKey(vk, 0)
        if shift:
            win32api.keybd_event(win32con.VK_SHIFT, win32api.MapVirtualKey(win32con.VK_SHIFT, 0), 0, 0)
        win32api.keybd_event(vk, scan, 0, 0)
        time.sleep(0.03)
        win32api.keybd_event(vk, scan, win32con.KEYEVENTF_KEYUP, 0)
        if shift:
            win32api.keybd_event(win32con.VK_SHIFT, win32api.MapVirtualKey(win32con.VK_SHIFT, 0),
                                 win32con.KEYEVENTF_KEYUP, 0)
        time.sleep(pausa)


def tecla(secuencia):
    """Envía teclas en sintaxis pywinauto: {ENTER}, {F2}, {TAB}, ^s (Ctrl+S), %a (Alt+A)..."""
    keyboard.send_keys(secuencia, pause=0.05)


if __name__ == "__main__":
    # Prueba: py -3.14-32 pizzagest.py <telefono> <codigo> [<codigo>...]   (añade "recoger" para recoger)
    import sys
    args = sys.argv[1:] or ["332233", "PMPR", "LCC"]
    tipo = "recoger" if "recoger" in args else "domicilio"
    args = [a for a in args if a != "recoger"]
    prueba = {"tipo": tipo, "cliente": {"telefono": args[0]},
              "lineas": [{"codigo": c, "cantidad": 1, "descripcion": c} for c in args[1:]]}
    print("Tienes 5 segundos para volver a PizzaGest...")
    time.sleep(5)
    try:
        introducir_pedido(prueba)
        print("Pedido introducido")
    except (NoListo, ErrorPedido, ErrorConector) as e:
        print(f"{type(e).__name__}: {e}")
