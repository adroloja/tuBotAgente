"""
Síntesis de voz → PCM int16 a 8 kHz (telefonía). Motor según config.TTS_MOTOR:
  - "edge":  Edge-TTS (nube de Microsoft) + ffmpeg para decodificar el MP3.
  - "piper": Piper local (ONNX, CPU), muy rápido. Voz configurada con PIPER_VOICE / PIPER_SPEAKER_ID.
  - "chatterbox": Chatterbox Multilingual (GPU, clonado de voz) en un servidor aparte (tts_chatterbox.py).
Si Piper o Chatterbox fallan, se cae a Edge-TTS para que la llamada nunca se quede muda.
"""
import asyncio
import contextlib
import os
import re
import threading

import edge_tts
import numpy as np

import config
from audio_telefonia import resample
from tts import limpiar_texto_para_voz

_DIR_PROYECTO = os.path.dirname(os.path.abspath(__file__))
_aviso_fallback_mostrado = False
# ¿La última sintetizar_pcm_8k_stream() terminó entera y con el motor configurado? (False si se cortó o cayó a Edge-TTS:
# ese audio no debe guardarse en la caché de frases fijas)
ultima_sintesis_ok = False


def tts_stream_remoto() -> bool:
    """Motores que solo existen en streaming (servidores de WSL salvo el chatterbox clásico, que sigue por /tts)."""
    return config.TTS_MOTOR not in ("edge", "piper", "kokoro", "chatterbox")


class SinAudioATiempo(Exception):
    """El motor local no dio el primer audio en TTS_RESPALDO_ESPERA_S (servidor saturado)."""


async def _trozos_8k(texto: str, motor: str, voz: str, espera_s: float):
    """PCM a 8 kHz de un motor. Con espera_s > 0, si el primer trozo no llega a tiempo se corta y lanza SinAudioATiempo."""
    import tts_stream
    rem = None
    async with contextlib.aclosing(tts_stream.stream_pcm(texto, motor=motor, voz=voz)) as gen:
        it = gen.__aiter__()
        while True:
            try:
                if rem is None and espera_s > 0:
                    async with asyncio.timeout(espera_s):   # mismo task: el generador se cierra limpio al vencer
                        pcm, sr = await it.__anext__()
                else:
                    pcm, sr = await it.__anext__()
            except StopAsyncIteration:
                break
            except TimeoutError:
                raise SinAudioATiempo(f"{motor} sin audio tras {espera_s:.1f}s") from None
            if rem is None:
                rem = tts_stream.RemuestreadorStream(sr, 8000)
            out = rem.procesar(pcm)
            if len(out):
                yield out
    if rem is not None:
        cola = rem.terminar()
        if len(cola):
            yield cola


async def sintetizar_pcm_8k_stream(texto: str, voz: str = "es-ES-ElviraNeural"):
    """Trozos de audio int16 a 8 kHz según los produce el motor (config.TTS_MOTOR). Si el motor falla o, con
    TTS_RESPALDO=cartesia, tarda más de TTS_RESPALDO_ESPERA_S en dar audio, pasa a Cartesia (misma voz clonada) el
    resto de la llamada; si eso tampoco da audio, Edge-TTS, para que la llamada nunca se quede muda.
    Métricas en tts_stream.ultimas_metricas."""
    import nube
    limpio = limpiar_texto_para_voz(texto)
    if not limpio:
        return
    global _aviso_fallback_mostrado, ultima_sintesis_ok
    ultima_sintesis_ok = False
    hubo_audio = False
    llamada = nube.llamada_actual()
    respaldo = nube.tts_disponible()
    motor = "cartesia" if (llamada and llamada.tts_nube and respaldo) else config.TTS_MOTOR
    motores = [motor] + (["cartesia"] if respaldo and motor != "cartesia" else [])
    normalizado = normalizar_precios_para_voz(limpio)
    for i, m in enumerate(motores):
        hay_siguiente = i + 1 < len(motores)
        try:
            espera = config.TTS_RESPALDO_ESPERA_S if hay_siguiente else 0.0
            async with contextlib.aclosing(_trozos_8k(normalizado, m, voz, espera)) as trozos:
                async for out in trozos:
                    hubo_audio = True
                    yield out
            if hubo_audio:
                # Solo se cachea (frases fijas) el audio del motor configurado, no el de un respaldo
                ultima_sintesis_ok = m == config.TTS_MOTOR
                return
            motivo = f"{m} no devolvió audio"
        except SinAudioATiempo as exc:
            motivo = str(exc)
        except Exception as exc:
            if hubo_audio:
                print(f"[tts] {m} se cortó a mitad ({type(exc).__name__}: {str(exc)[:150]})")
                return
            motivo = f"{m} falló ({type(exc).__name__}: {str(exc)[:150]})"
        if hay_siguiente:
            print(f"[tts] {motivo}: paso a Cartesia" + (" el resto de la llamada" if llamada else ""))
            if llamada:
                llamada.pasar_a_nube("tts", motivo)
        elif not _aviso_fallback_mostrado:
            print(f"[tts] {motivo}: uso Edge-TTS")
            _aviso_fallback_mostrado = True
    yield await _sintetizar_edge(limpio, voz)


async def sintetizar_pcm_8k(texto: str, voz: str = "es-ES-ElviraNeural") -> np.ndarray:
    limpio = limpiar_texto_para_voz(texto)
    if not limpio:
        return np.zeros(0, dtype=np.int16)

    if config.TTS_MOTOR in ("kokoro",) or tts_stream_remoto():
        trozos = [t async for t in sintetizar_pcm_8k_stream(texto, voz)]
        return np.concatenate(trozos) if trozos else np.zeros(0, dtype=np.int16)

    if config.TTS_MOTOR in ("piper", "chatterbox"):
        sintetizar = _sintetizar_piper if config.TTS_MOTOR == "piper" else _sintetizar_chatterbox
        try:
            return await asyncio.to_thread(sintetizar, normalizar_precios_para_voz(limpio))
        except Exception as exc:
            global _aviso_fallback_mostrado
            if not _aviso_fallback_mostrado:
                print(f"[tts] {config.TTS_MOTOR} falló ({type(exc).__name__}: {str(exc)[:150]}): uso Edge-TTS")
                _aviso_fallback_mostrado = True
    return await _sintetizar_edge(limpio, voz)


# ── Edge-TTS ──────────────────────────────────────────────────────────────

async def _sintetizar_edge(texto: str, voz: str) -> np.ndarray:
    mp3 = bytearray()
    async for chunk in edge_tts.Communicate(texto, voz).stream():
        if chunk["type"] == "audio":
            mp3.extend(chunk["data"])

    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-loglevel", "error", "-i", "pipe:0",
        "-f", "s16le", "-ar", "8000", "-ac", "1", "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    pcm, err = await proc.communicate(bytes(mp3))
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg falló: {err.decode(errors='replace')}")
    return np.frombuffer(pcm, dtype=np.int16)


# ── Piper ─────────────────────────────────────────────────────────────────

_piper = None
_piper_lock = threading.Lock()


def _ruta_voz_piper() -> str:
    carpeta = config.PIPER_VOICE_DIR
    if not os.path.isabs(carpeta):
        carpeta = os.path.join(_DIR_PROYECTO, carpeta)
    return os.path.join(carpeta, config.PIPER_VOICE + ".onnx")


def _cargar_piper():
    global _piper
    if _piper is None:
        from piper import PiperVoice
        _piper = PiperVoice.load(_ruta_voz_piper())
    return _piper


def sintetizar_piper_nativo(texto: str) -> tuple[np.ndarray, int]:
    """Audio int16 a la frecuencia nativa de la voz (para altavoces). El texto debe venir ya limpio y con precios en palabras."""
    from piper import SynthesisConfig

    with _piper_lock:  # una síntesis a la vez sobre la misma sesión ONNX
        voz = _cargar_piper()
        cfg = SynthesisConfig(
            speaker_id=config.PIPER_SPEAKER_ID if voz.config.num_speakers > 1 else None,
            length_scale=config.PIPER_LENGTH_SCALE,
        )
        trozos = [np.asarray(c.audio_int16_array) for c in voz.synthesize(texto, syn_config=cfg)]
        sr = voz.config.sample_rate
    if not trozos:
        return np.zeros(0, dtype=np.int16), sr
    return np.concatenate(trozos).astype(np.int16), sr


def _sintetizar_piper(texto: str) -> np.ndarray:
    pcm, sr = sintetizar_piper_nativo(texto)
    return resample(pcm, sr, 8000) if len(pcm) else pcm


def _sintetizar_chatterbox(texto: str) -> np.ndarray:
    import tts_chatterbox
    pcm, sr = tts_chatterbox.sintetizar(texto)
    return resample(pcm, sr, 8000) if len(pcm) else pcm


def precalentar_piper() -> None:
    """Carga la voz y hace una síntesis de prueba; lanza excepción si no se puede usar Piper."""
    if len(_sintetizar_piper("Hola, buenas noches.")) == 0:
        raise RuntimeError("Piper no produjo audio")


# ── Números y precios en palabras ─────────────────────────────────────────
# espeak lee "6,50€" como "seis coma cincuenta euro" y "12,00 euros" como "doce coma cero cero euros".

_UNIDADES = ["cero", "uno", "dos", "tres", "cuatro", "cinco", "seis", "siete", "ocho", "nueve", "diez", "once",
             "doce", "trece", "catorce", "quince", "dieciséis", "diecisiete", "dieciocho", "diecinueve", "veinte",
             "veintiuno", "veintidós", "veintitrés", "veinticuatro", "veinticinco", "veintiséis", "veintisiete",
             "veintiocho", "veintinueve"]
_DECENAS = {3: "treinta", 4: "cuarenta", 5: "cincuenta", 6: "sesenta", 7: "setenta", 8: "ochenta", 9: "noventa"}
_CENTENAS = {1: "cien", 2: "doscientos", 3: "trescientos", 4: "cuatrocientos", 5: "quinientos", 6: "seiscientos",
             7: "setecientos", 8: "ochocientos", 9: "novecientos"}


def _palabras(n: int) -> str:
    if n < 30:
        return _UNIDADES[n]
    if n < 100:
        d, u = divmod(n, 10)
        return _DECENAS[d] + (f" y {_UNIDADES[u]}" if u else "")
    if n < 1000:
        c, r = divmod(n, 100)
        base = "ciento" if (c == 1 and r) else _CENTENAS[c]
        return base + (f" {_palabras(r)}" if r else "")
    if n < 10000:
        m, r = divmod(n, 1000)
        return ("mil" if m == 1 else f"{_palabras(m)} mil") + (f" {_palabras(r)}" if r else "")
    return str(n)


def _apocopar(palabras: str) -> str:
    """'uno' → 'un' delante de un sustantivo: 'un euro', 'veintiún euros', 'treinta y un euros'."""
    if palabras.endswith("veintiuno"):
        return palabras[:-len("veintiuno")] + "veintiún"
    if palabras.endswith("uno"):
        return palabras[:-len("uno")] + "un"
    return palabras


def _precio_a_palabras(euros: int, centimos: int) -> str:
    if euros == 0 and centimos:
        return f"{_apocopar(_palabras(centimos))} {'céntimo' if centimos == 1 else 'céntimos'}"
    txt = f"{_apocopar(_palabras(euros))} {'euro' if euros == 1 else 'euros'}"
    return txt + (f" con {_palabras(centimos)}" if centimos else "")


def _decimales(d: str) -> int:
    return int(d.ljust(2, "0"))  # "5" → 50 céntimos


_RE_PRECIO = re.compile(r"(\d{1,4})(?:[.,](\d{1,2}))?\s*(?:€|\beuros?\b)", re.IGNORECASE)
_RE_DECIMAL = re.compile(r"(?<![\d.,])(\d{1,4})[.,](\d{1,2})(?![\d.,])")


# Tallas en siglas: el TTS lee "XXL" como una palabra; hay que deletrearla.
_RE_XXL = re.compile(r"\bxxl\b", re.IGNORECASE)


# Horas: '19:00' → 'siete de la tarde'. El TTS las leía "diecinueve cero cero" o directamente mal.
_RE_HORA = re.compile(r"(?<![\d:.,])((?:(?:a|de|desde|hasta|hacia|sobre)\s+)?las?\s+|(?:a|de|desde|hasta)\s+)?"
                      r"([01]?\d|2[0-3]):([0-5]\d)(?![\d:])(?:\s*(?:horas|hs?)\b\.?)?", re.IGNORECASE)


def _franja(h: int, m: int) -> str:
    """Parte del día para desambiguar las 12 horas: 7 de la tarde, 7 de la mañana..."""
    if h == 0:
        return "de la noche"
    if h < 6:
        return "de la madrugada"
    if h < 12:
        return "de la mañana"
    if h == 12:
        return "del mediodía"
    return "de la tarde" if h < 21 else "de la noche"


def hora_a_palabras(h: int, m: int, prefijo: str | None = None) -> str:
    """(19, 30, 'a las') → 'a las siete y media de la tarde'; (13, 0, 'las') → 'la una de la tarde'.
    Con 'menos' cuando faltan 15 minutos o menos: 19:45 → 'las ocho menos cuarto de la tarde'."""
    h_dicha, franja_h = h, h
    if m >= 45:                      # 'menos cuarto' se dice respecto a la hora siguiente
        h_dicha = franja_h = (h + 1) % 24
    h12 = h_dicha % 12 or 12
    palabra = "una" if h12 == 1 else _palabras(h12)
    if m == 0:
        minutos = ""
    elif m == 15:
        minutos = " y cuarto"
    elif m == 30:
        minutos = " y media"
    elif m == 45:
        minutos = " menos cuarto"
    elif m == 50:
        minutos = " menos diez"
    elif m == 55:
        minutos = " menos cinco"
    else:
        minutos = f" y {_palabras(m)}"
    if m == 0 and h12 == 12 and h in (0, 12):
        franja = "de la noche" if h == 0 else "del mediodía"
    else:
        franja = _franja(franja_h, m)
    cuerpo = f"{palabra}{minutos} {franja}"
    if prefijo is None:
        return cuerpo
    prep = prefijo.lower().split()[0]
    prep = "" if prep in ("la", "las") else prep + " "     # 'a las', 'de las', 'hasta las'... (o solo 'las')
    return f"{prep}{'la' if h12 == 1 else 'las'} {cuerpo}"


def _hora_en_voz(m: re.Match) -> str:
    return hora_a_palabras(int(m.group(2)), int(m.group(3)), m.group(1).strip() if m.group(1) else None)


def normalizar_precios_para_voz(texto: str) -> str:
    """'6,50€' → 'seis euros con cincuenta'; '12,00 euros' → 'doce euros'; '6,50' → 'seis con cincuenta'.
    '19:30' → 'siete y media de la tarde'. También deletrea las siglas de talla: 'XXL' → 'equis equis ele'."""
    texto = _RE_XXL.sub("equis equis ele", texto)
    texto = _RE_HORA.sub(_hora_en_voz, texto)
    texto = _RE_PRECIO.sub(lambda m: _precio_a_palabras(int(m.group(1)), _decimales(m.group(2) or "0")), texto)

    def decimal(m):
        entero, cent = int(m.group(1)), _decimales(m.group(2))
        return _palabras(entero) + (f" con {_palabras(cent)}" if cent else "")

    return _RE_DECIMAL.sub(decimal, texto)
