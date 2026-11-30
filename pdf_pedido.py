import os
import re
import smtplib
import unicodedata
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
from fpdf import FPDF
import config
from carta import descripcion_item


_ARIAL = r"C:\Windows\Fonts\arial.ttf"
_ARIAL_BOLD = r"C:\Windows\Fonts\arialbd.ttf"


def _eur(importe: float) -> str:
    return f"{importe:.2f}".replace(".", ",") + "€"


def _texto_programado(datos: dict) -> str:
    """'martes 01/12/2026 a las 21:00' (el pedido es para esa hora, no para ya)."""
    try:
        d = datetime.fromisoformat(datos["programado"])
    except (KeyError, TypeError, ValueError):
        return str(datos.get("programado"))
    dia = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"][d.weekday()]
    return f"{dia} {d.strftime('%d/%m/%Y')} a las {d.strftime('%H:%M')}"


def _texto_pago(datos: dict) -> str:
    pago = (datos.get("forma_pago") or "—").capitalize()
    if datos.get("paga_con"):
        pago += f" (paga con {_eur(float(datos['paga_con']))})"
    return pago


def _nombre_para_fichero(nombre) -> str:
    """ASCII sin acentos ni caracteres de ruta: 'Adrián' → 'Adrian'. Un nombre con acentos rompía el adjunto del email."""
    texto = unicodedata.normalize("NFKD", str(nombre or "")).encode("ascii", "ignore").decode()
    texto = re.sub(r"[^A-Za-z0-9]+", "_", texto).strip("_")
    return texto[:40] or "cliente"


def generar_pdf_pedido(datos: dict, nombre_restaurante: str) -> str:
    os.makedirs("pedidos", exist_ok=True)

    ahora = datetime.now()
    timestamp = ahora.strftime("%Y%m%d_%H%M%S")
    nombre_cliente = _nombre_para_fichero(datos.get("nombre_cliente"))
    nombre_archivo = f"pedidos/pedido_{timestamp}_{nombre_cliente}.pdf"

    pdf = FPDF()
    if os.path.exists(_ARIAL) and os.path.exists(_ARIAL_BOLD):
        pdf.add_font("Arial", "", _ARIAL)
        pdf.add_font("Arial", "B", _ARIAL_BOLD)
        fuente, _t = "Arial", str
    else:
        # Helvetica solo admite latin-1: sustituir € y —
        fuente = "Helvetica"
        _t = lambda s: str(s).replace("€", " EUR").replace("—", "-")
    pdf.add_page()
    pdf.set_auto_page_break(auto=True, margin=15)

    # Cabecera
    pdf.set_font(fuente, "B", 20)
    pdf.set_fill_color(220, 50, 50)
    pdf.set_text_color(255, 255, 255)
    pdf.cell(0, 14, _t(nombre_restaurante), new_x="LMARGIN", new_y="NEXT", align="C", fill=True)

    pdf.set_text_color(0, 0, 0)
    pdf.ln(4)

    # Subtítulo
    pdf.set_font(fuente, "B", 13)
    pdf.cell(0, 8, "TICKET DE PEDIDO", new_x="LMARGIN", new_y="NEXT", align="C")
    pdf.ln(2)

    # Fecha y hora
    pdf.set_font(fuente, "", 10)
    pdf.cell(0, 6, ahora.strftime("Fecha: %d/%m/%Y  Hora: %H:%M:%S"), new_x="LMARGIN", new_y="NEXT", align="C")
    pdf.ln(5)

    # Datos del pedido
    pdf.set_font(fuente, "B", 11)
    pdf.set_fill_color(240, 240, 240)
    pdf.cell(0, 8, "Datos del pedido", new_x="LMARGIN", new_y="NEXT", fill=True)
    pdf.set_font(fuente, "", 11)

    tipo = datos.get("tipo_pedido", "—").capitalize()
    cliente = datos.get("nombre_cliente", "—")
    direccion = datos.get("direccion") or "—"

    pdf.cell(50, 7, "Tipo:")
    pdf.cell(0, 7, _t(tipo), new_x="LMARGIN", new_y="NEXT")
    if datos.get("programado"):
        pdf.set_font(fuente, "B", 11)
        pdf.cell(50, 7, "PROGRAMADO PARA:")
        pdf.cell(0, 7, _t(_texto_programado(datos)), new_x="LMARGIN", new_y="NEXT")
        pdf.set_font(fuente, "", 11)
    pdf.cell(50, 7, "Cliente:")
    pdf.cell(0, 7, _t(cliente), new_x="LMARGIN", new_y="NEXT")
    if datos.get("telefono"):
        pdf.cell(50, 7, "Teléfono:")
        pdf.cell(0, 7, _t(datos["telefono"]), new_x="LMARGIN", new_y="NEXT")
    if datos.get("tipo_pedido") == "domicilio":
        pdf.cell(50, 7, "Dirección:")
        pdf.cell(0, 7, _t(direccion), new_x="LMARGIN", new_y="NEXT")
        pdf.cell(50, 7, "Pago:")
        pdf.cell(0, 7, _t(_texto_pago(datos)), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)

    # Tabla de artículos
    pdf.set_font(fuente, "B", 11)
    pdf.set_fill_color(240, 240, 240)
    pdf.cell(0, 8, "Artículos del pedido", new_x="LMARGIN", new_y="NEXT", fill=True)

    # Cabecera de tabla
    pdf.set_font(fuente, "B", 10)
    pdf.set_fill_color(200, 200, 200)
    pdf.cell(15, 7, "Cant.", border=1, fill=True, align="C")
    pdf.cell(85, 7, "Artículo", border=1, fill=True)
    pdf.cell(30, 7, "Precio ud.", border=1, fill=True, align="R")
    pdf.cell(0, 7, "Importe", border=1, fill=True, align="R", new_x="LMARGIN", new_y="NEXT")

    # Filas
    pdf.set_font(fuente, "", 10)
    total_numerico = 0.0

    for item in datos.get("items", []):
        cantidad = int(item.get("cantidad") or 1)
        nombre = descripcion_item(item) if item.get("nombre") else ""  # talla, mitad, extras y "sin" para la cocina
        try:
            if item.get("precio_unitario") is not None:
                unitario = float(item["precio_unitario"])
            else:
                unitario = float(item.get("precio", "").replace("€", "").replace(",", ".").strip())
            importe = unitario * cantidad
            total_numerico += importe
        except (ValueError, AttributeError):
            unitario = importe = None

        # El nombre puede ocupar varias líneas (extras, "sin"): se dibuja primero y el resto de celdas toman su alto
        y0 = pdf.get_y()
        pdf.set_xy(25, y0)
        pdf.multi_cell(85, 7, _t(nombre), border=1, new_x="RIGHT", new_y="TOP")
        alto = max(7.0, pdf.get_y() - y0)
        pdf.set_xy(10, y0)
        pdf.cell(15, alto, str(cantidad), border=1, align="C")
        pdf.set_xy(110, y0)
        pdf.cell(30, alto, _t(_eur(unitario)) if unitario is not None else "—", border=1, align="R")
        pdf.cell(0, alto, _t(_eur(importe)) if importe is not None else "—", border=1, align="R", new_x="LMARGIN", new_y="NEXT")
        pdf.set_y(y0 + alto)

    recargo = float(datos.get("recargo_domicilio") or 0)
    if recargo:
        pdf.cell(130, 7, "Recargo de domicilio:", border=1, align="R")
        pdf.cell(0, 7, _t(_eur(recargo)), border=1, align="R", new_x="LMARGIN", new_y="NEXT")
        total_numerico += recargo

    # Total
    pdf.set_font(fuente, "B", 11)
    pdf.cell(130, 8, "TOTAL:", border=1, align="R")
    if datos.get("total") is not None:  # el total guardado en el pedido (mismo que se dijo al cliente y va en el email)
        total_numerico = float(datos["total"])
    total_str = f"{total_numerico:.2f}€".replace(".", ",") if total_numerico > 0 else "—"
    pdf.cell(0, 8, _t(total_str), border=1, align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(5)

    # Notas
    notas = (datos.get("notas") or "").strip()
    if notas:
        pdf.set_font(fuente, "B", 11)
        pdf.set_fill_color(240, 240, 240)
        pdf.cell(0, 8, "Notas", new_x="LMARGIN", new_y="NEXT", fill=True)
        pdf.set_font(fuente, "", 10)
        pdf.multi_cell(0, 6, _t(notas))

    pdf.output(nombre_archivo)
    print(f"  PDF generado: {nombre_archivo}")
    return nombre_archivo


def enviar_email_pedido(ruta_pdf: str, datos: dict, nombre_restaurante: str):
    if not config.EMAIL_SENDER or not config.EMAIL_PASSWORD or not config.EMAIL_RECIPIENT:
        print("  [email] Credenciales no configuradas, saltando envío.")
        return

    ahora = datetime.now().strftime("%d/%m/%Y %H:%M")
    cliente = datos.get("nombre_cliente", "—")
    tipo = datos.get("tipo_pedido", "—")

    asunto = f"Nuevo pedido {nombre_restaurante} — {cliente} ({tipo}) — {ahora}"
    if datos.get("programado"):
        asunto = f"PROGRAMADO {_texto_programado(datos)} — " + asunto

    items = datos.get("items", [])
    cuerpo_items = "\n".join(
        f"  - {it.get('cantidad', 1)}x {descripcion_item(it) if it.get('nombre') else ''}"
        f" @ {_eur(float(it['precio_unitario'])) if it.get('precio_unitario') is not None else it.get('precio', '')}"
        for it in items
    )

    cuerpo = (
        f"Nuevo pedido recibido en {nombre_restaurante}\n"
        f"{'=' * 40}\n"
        f"Fecha/Hora: {ahora}\n"
        f"Cliente: {cliente}\n"
    )
    if datos.get("telefono"):
        cuerpo += f"Teléfono: {datos['telefono']}\n"
    cuerpo += f"Tipo: {tipo}\n"
    if datos.get("programado"):
        cuerpo += f"PROGRAMADO PARA: {_texto_programado(datos)}\n"
    if datos.get("tipo_pedido") == "domicilio":
        cuerpo += f"Dirección: {datos.get('direccion', '—')}\n"
        cuerpo += f"Pago: {_texto_pago(datos)}\n"
    cuerpo += f"\nArtículos:\n{cuerpo_items}\n"
    if datos.get("recargo_domicilio"):
        cuerpo += f"  - Recargo de domicilio: {_eur(float(datos['recargo_domicilio']))}\n"
    if datos.get("total") is not None:
        cuerpo += f"\nTOTAL: {_eur(float(datos['total']))}\n"
    if datos.get("notas"):
        cuerpo += f"\nNotas: {datos['notas']}\n"

    msg = MIMEMultipart()
    msg["From"] = config.EMAIL_SENDER
    msg["To"] = config.EMAIL_RECIPIENT
    msg["Subject"] = asunto
    msg.attach(MIMEText(cuerpo, "plain", "utf-8"))

    # Adjuntar PDF
    with open(ruta_pdf, "rb") as f:
        parte = MIMEBase("application", "pdf")
        parte.set_payload(f.read())
    encoders.encode_base64(parte)
    # filename como parámetro (no dentro de un string): así el módulo email lo formatea/codifica bien
    parte.add_header("Content-Disposition", "attachment", filename=os.path.basename(ruta_pdf))
    msg.attach(parte)

    with smtplib.SMTP("smtp.gmail.com", 587) as servidor:
        servidor.ehlo()
        servidor.starttls()
        servidor.login(config.EMAIL_SENDER, config.EMAIL_PASSWORD)
        servidor.sendmail(config.EMAIL_SENDER, config.EMAIL_RECIPIENT, msg.as_string())

    print(f"  Email enviado a {config.EMAIL_RECIPIENT}")
