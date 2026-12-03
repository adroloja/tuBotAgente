"""
Registro de cada llamada en un JSON (llamadas/AAAAMMDD_HHMMSS_<teléfono>.json): quién llamó, qué se dijo,
qué herramientas se usaron, cuánto tardó cada fase y cómo acabó. Sirve para depurar y mejorar el agente.

Privacidad (RGPD/LOPDGDD): contiene nombre, teléfono y dirección del cliente. Se guarda solo en local; el
agente avisa en el saludo (config.AVISO_PRIVACIDAD), lo antiguo se borra solo (RETENCION_DIAS_*) y se puede
borrar todo lo de un cliente con `py registro_llamada.py borrar --telefono ...`. Ver el bloque CLI al final.
"""
import json
import os
import re
from datetime import datetime

import config

_DIR_PROYECTO = os.path.dirname(os.path.abspath(__file__))


class RegistroLlamada:
    def __init__(self, telefono: str | None = None, destino: str | None = None):
        self.inicio = datetime.now()
        self.datos = {
            "inicio": self.inicio.isoformat(timespec="seconds"),
            "telefono": telefono,
            "destino": destino,
            "config": {
                "llm_proveedor": config.LLM_PROVIDER,
                "llm": config.LLM_MODEL if config.LLM_PROVIDER == "openai" else config.OLLAMA_MODEL,
                "stt": config.STT_MOTOR,
                "whisper": f"{config.WHISPER_MODEL} ({config.WHISPER_DEVICE})" if config.STT_MOTOR == "whisper" else None,
                "stt_modelo": {"parakeet": config.PARAKEET_MODEL, "qwen3asr": config.QWEN3ASR_MODEL}.get(config.STT_MOTOR),
                "tts": config.TTS_MOTOR,
                "vad_silencio_s": config.VOIP_SILENCE_DURATION,
            },
        }
        self.turnos: list[dict] = []
        self.eventos: list[str] = []

    def guardar_audio(self, audio, texto: str | None) -> str | None:
        """WAV 16 kHz del turno del cliente + un .txt con lo que entendió el motor (borrador para corregir a mano)."""
        if not config.GUARDAR_AUDIO:
            return None
        import wave

        import numpy as np
        carpeta = config.LLAMADAS_DIR if os.path.isabs(config.LLAMADAS_DIR) else os.path.join(_DIR_PROYECTO, config.LLAMADAS_DIR)
        carpeta = os.path.join(carpeta, "audio", self.inicio.strftime("%Y%m%d_%H%M%S"))
        os.makedirs(carpeta, exist_ok=True)
        self._n_audio = getattr(self, "_n_audio", 0) + 1
        base = os.path.join(carpeta, f"turno_{self._n_audio:02d}")
        pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16)
        with wave.open(base + ".wav", "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(pcm.tobytes())
        with open(base + ".txt", "w", encoding="utf-8") as f:
            f.write((texto or "") + "\n")
        return base + ".wav"

    def evento(self, texto: str):
        self.eventos.append(f"+{(datetime.now() - self.inicio).total_seconds():.1f}s {texto}")

    def turno(self, cliente: str, agente: str, tiempos: dict, herramientas: list[dict]):
        self.turnos.append({
            "t": round((datetime.now() - self.inicio).total_seconds(), 1),
            "cliente": cliente,
            "agente": agente,
            "tiempos_s": {k: round(v, 3) for k, v in tiempos.items() if v is not None},
            "herramientas": herramientas,
        })

    def guardar(self, resultado: str, pedido: dict | None = None) -> str | None:
        """resultado: pedido_confirmado | reserva | sin_pedido | transferida | error. Devuelve la ruta (None si está desactivado)."""
        if not config.GUARDAR_LLAMADAS:
            return None
        self.datos["duracion_s"] = round((datetime.now() - self.inicio).total_seconds(), 1)
        self.datos["resultado"] = resultado
        self.datos["pedido"] = pedido
        self.datos["turnos"] = self.turnos
        self.datos["eventos"] = self.eventos

        carpeta = config.LLAMADAS_DIR
        if not os.path.isabs(carpeta):
            carpeta = os.path.join(_DIR_PROYECTO, carpeta)
        os.makedirs(carpeta, exist_ok=True)
        numero = re.sub(r"[^0-9]", "", self.datos["telefono"] or "") or "sin_numero"
        ruta = os.path.join(carpeta, f"{self.inicio.strftime('%Y%m%d_%H%M%S')}_{numero}.json")
        with open(ruta, "w", encoding="utf-8") as f:
            json.dump(self.datos, f, ensure_ascii=False, indent=2, default=str)
        return ruta


# =====================================================================================================
# Consulta, aprendizaje y RGPD sobre las llamadas guardadas
#
#   py registro_llamada.py listar [--ultimas 20] [--resultado sin_pedido]
#   py registro_llamada.py ver 20261016_195944            # transcripción legible (vale un trozo del nombre)
#   py registro_llamada.py buscar "sin gluten"            # texto en lo que dijo cliente o agente
#   py registro_llamada.py aprender                       # qué falla: llamadas sin pedido, errores de herramientas,
#                                                         # "¿me lo repites?", platos no encontrados, latencias
#   py registro_llamada.py exportar dataset.jsonl         # conversaciones seudonimizadas para evaluar/ajustar el agente
#   py registro_llamada.py borrar --telefono +34600123456 # derecho de supresión (RGPD art. 17): llamadas + audio
#   py registro_llamada.py purgar                         # borra lo más antiguo que RETENCION_DIAS_* (también al arrancar)
# =====================================================================================================
import glob
import hashlib
import shutil
from collections import Counter
from datetime import timedelta


def _carpeta() -> str:
    c = config.LLAMADAS_DIR
    return c if os.path.isabs(c) else os.path.join(_DIR_PROYECTO, c)


def _ficheros() -> list[str]:
    return sorted(glob.glob(os.path.join(_carpeta(), "2*.json")))


def _cargar(ruta: str) -> dict | None:
    try:
        with open(ruta, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _id(ruta: str) -> str:
    return os.path.basename(ruta)[:-5]


def _audio_de(ruta: str) -> str:
    return os.path.join(_carpeta(), "audio", _id(ruta)[:15])


def purgar_antiguos(dias_llamadas: int | None = None, dias_audio: int | None = None, verbose: bool = False) -> tuple[int, int]:
    """Aplica el plazo de conservación (RGPD art. 5.1.e). 0 = no borrar nunca. Devuelve (llamadas, carpetas de audio) borradas."""
    dias_llamadas = config.RETENCION_DIAS_LLAMADAS if dias_llamadas is None else dias_llamadas
    dias_audio = config.RETENCION_DIAS_AUDIO if dias_audio is None else dias_audio
    ahora = datetime.now()
    n_ll = n_au = 0
    if dias_llamadas > 0:
        for ruta in _ficheros():
            try:
                fecha = datetime.strptime(_id(ruta)[:15], "%Y%m%d_%H%M%S")
            except ValueError:
                continue
            if ahora - fecha > timedelta(days=dias_llamadas):
                os.remove(ruta)
                n_ll += 1
    if dias_audio > 0:
        for carpeta in glob.glob(os.path.join(_carpeta(), "audio", "2*")):
            try:
                fecha = datetime.strptime(os.path.basename(carpeta)[:15], "%Y%m%d_%H%M%S")
            except ValueError:
                continue
            if ahora - fecha > timedelta(days=dias_audio):
                shutil.rmtree(carpeta, ignore_errors=True)
                n_au += 1
    if verbose or n_ll or n_au:
        print(f"[registro] Conservación: borradas {n_ll} llamadas (> {dias_llamadas} días) y {n_au} carpetas de audio (> {dias_audio} días)")
    return n_ll, n_au


def _normalizar_tel(t: str | None) -> str:
    d = re.sub(r"[^0-9]", "", t or "")
    return d[2:] if d.startswith("34") and len(d) == 11 else d


def _seudonimo(telefono: str | None) -> str:
    """Mismo cliente → mismo código, sin guardar el número. La sal (REGISTRO_SAL) hace que no se pueda revertir probando números."""
    if not telefono:
        return "anonimo"
    return "cli_" + hashlib.sha256((config.REGISTRO_SAL + _normalizar_tel(telefono)).encode()).hexdigest()[:10]


_RE_TEL = re.compile(r"(?<!\d)(?:\+?34[\s.-]?)?[6789](?:[\s.-]?\d){8}(?!\d)")
_RE_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")


def _limpiar_texto(texto: str, pedido: dict | None) -> str:
    """Quita teléfonos, emails y los datos personales del pedido (nombre, dirección) que aparezcan en el texto."""
    texto = _RE_TEL.sub("[TELEFONO]", texto or "")
    texto = _RE_EMAIL.sub("[EMAIL]", texto)
    for campo, marca in (("nombre", "[NOMBRE]"), ("cliente", "[NOMBRE]"), ("nombre_cliente", "[NOMBRE]"),
                         ("direccion", "[DIRECCION]"), ("direccion_entrega", "[DIRECCION]")):
        valor = (pedido or {}).get(campo)
        if isinstance(valor, str) and len(valor.strip()) >= 3:
            for trozo in {valor.strip(), *[p for p in re.split(r"[,\s]+", valor) if len(p) >= 4 and not p.isdigit()]}:
                texto = re.sub(re.escape(trozo), marca, texto, flags=re.IGNORECASE)
    return texto


_CAMPOS_PERSONALES = {"nombre", "cliente", "nombre_cliente", "telefono", "direccion", "direccion_entrega", "email", "notas"}


def _cmd_listar(a):
    filas = [(r, d) for r in _ficheros() if (d := _cargar(r))]
    if a.resultado:
        filas = [(r, d) for r, d in filas if d.get("resultado") == a.resultado]
    for ruta, d in filas[-a.ultimas:]:
        primera = next((t["cliente"] for t in d.get("turnos", []) if not t["cliente"].startswith("(")), "")
        print(f"{_id(ruta):30} {d.get('duracion_s', 0):6.0f}s  {d.get('resultado', '?'):18} {len(d.get('turnos', [])):2} turnos  {primera[:60]}")
    print(f"\n{len(filas)} llamadas")


def _buscar_una(trozo: str) -> str:
    rutas = [r for r in _ficheros() if trozo in _id(r)]
    if not rutas:
        raise SystemExit(f"No hay ninguna llamada que contenga '{trozo}'")
    return rutas[-1]


def _cmd_ver(a):
    ruta = _buscar_una(a.llamada)
    d = _cargar(ruta)
    print(f"{_id(ruta)}  ·  {d.get('inicio')}  ·  {d.get('duracion_s')}s  ·  {d.get('resultado')}  ·  {d.get('config', {}).get('llm')}")
    for t in d.get("turnos", []):
        print(f"\n[{t['t']:6.1f}s] CLIENTE: {t['cliente']}")
        for h in t.get("herramientas", []):
            print(f"          · {h['nombre']}({json.dumps(h.get('args'), ensure_ascii=False)}) → {' · '.join(str(h.get('resultado')).split(chr(10)))[:140]}")
        lat = t.get("tiempos_s", {}).get("latencia_total_s")
        print(f"          AGENTE: {t['agente']}" + (f"   ({lat:.2f}s)" if lat else ""))
    if d.get("pedido"):
        print("\nPEDIDO:", json.dumps(d["pedido"], ensure_ascii=False, indent=2))
    if a.eventos:
        print("\nEVENTOS:\n  " + "\n  ".join(d.get("eventos", [])))


def _cmd_buscar(a):
    patron = re.compile(re.escape(a.texto), re.IGNORECASE)
    n = 0
    for ruta in _ficheros():
        d = _cargar(ruta) or {}
        for t in d.get("turnos", []):
            for quien in ("cliente", "agente"):
                if patron.search(t.get(quien) or ""):
                    print(f"{_id(ruta):30} {quien:7} {t[quien][:110]}")
                    n += 1
    print(f"\n{n} coincidencias")


_RE_REPITE = re.compile(r"me lo repite|repetir|no (?:le|te) (?:he )?(?:entendido|o[ií]do)|perdon[ae]?,? ¿", re.IGNORECASE)


def _cmd_aprender(a):
    llamadas = [(r, d) for r in _ficheros() if (d := _cargar(r))][-a.ultimas:]
    if not llamadas:
        raise SystemExit("No hay llamadas guardadas")
    res = Counter(d.get("resultado") for _, d in llamadas)
    print(f"== {len(llamadas)} llamadas ==")
    for k, v in res.most_common():
        print(f"  {k:20} {v:4}  ({v / len(llamadas):.0%})")

    herr, herr_err, no_encontrados, repites, lat = Counter(), Counter(), Counter(), [], []
    abandonos = []
    for ruta, d in llamadas:
        turnos = d.get("turnos", [])
        for t in turnos:
            for h in t.get("herramientas", []):
                herr[h["nombre"] or "(sin nombre: tool call mal formada)"] += 1
                r = str(h.get("resultado", ""))
                if r.startswith("ERROR") or "no encontr" in r.lower() or "no existe" in r.lower():
                    herr_err[f"{h['nombre']}: {r[:90]}"] += 1
                    if h["nombre"] == "buscar_plato":
                        nombre = str((h.get("args") or {}).get("nombre") or "").lower()
                        no_encontrados[nombre or f"(llamada sin argumentos, modelo {d.get('config', {}).get('llm')})"] += 1
            if _RE_REPITE.search(t.get("agente") or ""):
                repites.append((_id(ruta), t.get("cliente", "")))
            if (v := t.get("tiempos_s", {}).get("latencia_total_s")) is not None:
                lat.append(v)
        if d.get("resultado") == "sin_pedido" and len(turnos) > 1:
            ultimo = turnos[-1]
            abandonos.append((_id(ruta), ultimo.get("cliente", ""), ultimo.get("agente", "")))

    print("\n== Herramientas usadas ==")
    for k, v in herr.most_common():
        print(f"  {k:25} {v}")
    if herr_err:
        print("\n== Errores de herramientas (el modelo pidió algo que la carta/validación rechazó) ==")
        for k, v in herr_err.most_common(15):
            print(f"  {v:3}× {k}")
    if no_encontrados:
        print("\n== Platos que buscaron y no se encontraron (¿sinónimos o nombres mal transcritos?) ==")
        for k, v in no_encontrados.most_common(15):
            print(f"  {v:3}× {k}")
    if repites:
        print(f"\n== El agente pidió repetir {len(repites)} veces (posibles fallos de STT) — lo que se transcribió ==")
        for i, c in repites[-10:]:
            print(f"  {i:30} «{c[:80]}»")
    if abandonos:
        print(f"\n== Llamadas con conversación pero sin pedido ({len(abandonos)}) — último intercambio ==")
        for i, c, ag in abandonos[-10:]:
            print(f"  {i}\n     cliente: {c[:90]}\n     agente:  {ag[:90]}")
    if lat:
        lat.sort()
        print(f"\n== Latencia (fin del cliente → primer audio) ==  mediana {lat[len(lat) // 2]:.2f}s · "
              f"p90 {lat[int(len(lat) * 0.9)]:.2f}s · máx {lat[-1]:.2f}s  ({len(lat)} turnos)")
    print("\nPara ver una llamada entera: py registro_llamada.py ver <id>")


def _cmd_exportar(a):
    n = 0
    with open(a.salida, "w", encoding="utf-8") as f:
        for ruta in _ficheros():
            d = _cargar(ruta)
            if not d or (a.solo_pedidos and d.get("resultado") != "pedido_confirmado"):
                continue
            pedido = d.get("pedido") or {}
            mensajes = []
            for t in d.get("turnos", []):
                if not t["cliente"].startswith("("):
                    mensajes.append({"role": "user", "content": _limpiar_texto(t["cliente"], pedido)})
                for h in t.get("herramientas", []):
                    mensajes.append({"role": "tool", "name": h["nombre"],
                                     "args": json.loads(_limpiar_texto(json.dumps(h.get("args"), ensure_ascii=False), pedido)),
                                     "content": _limpiar_texto(str(h.get("resultado", "")), pedido)})
                mensajes.append({"role": "assistant", "content": _limpiar_texto(t["agente"], pedido)})
            f.write(json.dumps({
                "id": hashlib.sha256(_id(ruta).encode()).hexdigest()[:12],
                "cliente": _seudonimo(d.get("telefono")),
                "fecha": (d.get("inicio") or "")[:10],
                "resultado": d.get("resultado"),
                "modelo": d.get("config", {}).get("llm"),
                "pedido": {k: v for k, v in pedido.items() if k not in _CAMPOS_PERSONALES} or None,
                "mensajes": mensajes,
            }, ensure_ascii=False) + "\n")
            n += 1
    print(f"{n} conversaciones exportadas a {a.salida} (sin teléfono, nombre, dirección ni email).")
    print("Revísalo antes de compartirlo: un cliente puede decir datos personales que no se detectan solos.")


def _cmd_borrar(a):
    objetivo = _normalizar_tel(a.telefono)
    if len(objetivo) < 6:
        raise SystemExit("Teléfono no válido")
    rutas = [r for r in _ficheros() if _normalizar_tel((_cargar(r) or {}).get("telefono")) == objetivo]
    if not rutas:
        print("No hay llamadas de ese número.")
        return
    print(f"{len(rutas)} llamadas de {a.telefono}:\n  " + "\n  ".join(_id(r) for r in rutas))
    if not a.si and input("¿Borrarlas junto con su audio? (s/N) ").strip().lower() not in ("s", "si", "sí"):
        print("Cancelado.")
        return
    for r in rutas:
        os.remove(r)
        shutil.rmtree(_audio_de(r), ignore_errors=True)
    print(f"Borradas. Recuerda borrar también sus PDF en pedidos/ y los correos de pedido si los hubiera.")


def _main():
    import argparse
    p = argparse.ArgumentParser(description="Consultar, analizar y gestionar las llamadas guardadas en " + config.LLAMADAS_DIR)
    s = p.add_subparsers(dest="cmd", required=True)
    x = s.add_parser("listar"); x.add_argument("--ultimas", type=int, default=30); x.add_argument("--resultado")
    x.set_defaults(f=_cmd_listar)
    x = s.add_parser("ver"); x.add_argument("llamada", help="id o trozo (p. ej. 20261016_1959)"); x.add_argument("--eventos", action="store_true")
    x.set_defaults(f=_cmd_ver)
    x = s.add_parser("buscar"); x.add_argument("texto"); x.set_defaults(f=_cmd_buscar)
    x = s.add_parser("aprender"); x.add_argument("--ultimas", type=int, default=100000); x.set_defaults(f=_cmd_aprender)
    x = s.add_parser("exportar"); x.add_argument("salida"); x.add_argument("--solo-pedidos", action="store_true")
    x.set_defaults(f=_cmd_exportar)
    x = s.add_parser("borrar"); x.add_argument("--telefono", required=True); x.add_argument("--si", action="store_true", help="sin confirmar")
    x.set_defaults(f=_cmd_borrar)
    x = s.add_parser("purgar"); x.set_defaults(f=lambda a: purgar_antiguos(verbose=True))
    a = p.parse_args()
    a.f(a)


if __name__ == "__main__":
    _main()
