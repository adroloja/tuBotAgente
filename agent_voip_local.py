"""
Llamada telefónica atendida con el modelo local: Telnyx (μ-law 8 kHz) → STT → LLM → TTS → Telnyx.

Mientras el agente piensa o habla se descarta el audio entrante, salvo que el cliente le interrumpa (barge-in).
Dos atajos para acortar el silencio antes de contestar:
  - Transcripción anticipada (VOIP_STT_ANTICIPO_S): el STT arranca al primer silencio corto, antes de dar el turno por cerrado.
  - Frases fijas (TTS_CACHE_FRASES): muletillas, saludo y frase de error se sintetizan una vez y luego salen de memoria.
"""
import asyncio
import base64
import contextlib
import json
import threading
import time
from collections import deque

import numpy as np
from colorama import Fore, Style

import config
import nube
import stt
import vad
from agent_local import AgenteLocal, es_despedida
from audio_telefonia import resample, ulaw_decode, ulaw_encode
from registro_llamada import RegistroLlamada
import tts_pcm
from tts_pcm import sintetizar_pcm_8k_stream

SR = 8000
_PRE_ROLL_CHUNKS = 15       # ~300 ms previos al inicio de voz, para no cortar la primera sílaba
# Telnyx reproduce un poco después de recibir (red + búfer): sin este margen la despedida se cortaba al colgar
_MARGEN_COLGAR_S = 1.0
_CHUNK_ENVIO_SEG = 2        # tamaño de cada mensaje de audio hacia Telnyx
_FRASE_ERROR = "Perdona, ¿me lo repites?"
# Repreguntas cuando el cliente calla o no se le entiende (VOIP_REPREGUNTA_S)
_FRASE_NO_ENTENDIDO = "Perdone, no le he entendido bien. ¿Me lo puede repetir?"
_FRASE_NO_OIDO = "Perdone, no le he oído."
_FRASE_SIGUE_AHI = "¿Hola? ¿Sigue ahí?"
_FRASE_COLGAR_SILENCIO = "Parece que no le oigo bien. Si quiere, vuelva a llamarnos. ¡Hasta luego!"
_HABLA_MIN_REPREGUNTA_S = 0.08   # voz más corta que esto al cerrar un turno se toma por ruido, no por un "sí" perdido


def _ultima_pregunta(texto: str) -> str:
    """La última frase con interrogación de lo que dijo el agente ("" si no preguntó nada)."""
    fin = texto.rfind("?")
    if fin < 0:
        return ""
    ini = texto.rfind("¿", 0, fin)
    if ini < 0:
        return ""
    return texto[ini:fin + 1].strip()


def frase_repregunta(n: int, ultima_respuesta: str, no_entendido: bool) -> str:
    """Qué decir en la repregunta nº n (1, 2...) tras lo último que dijo el agente."""
    if no_entendido:
        return _FRASE_NO_ENTENDIDO
    pregunta = _ultima_pregunta(ultima_respuesta)
    if n == 1 and pregunta:
        return f"{_FRASE_NO_OIDO} {pregunta}"
    return _FRASE_SIGUE_AHI

# ── Frases fijas ya sintetizadas ────────────────────────────────────────────
_frases_fijas: set[str] = set()                    # textos que siempre suenan igual (muletillas, saludos, error)
_audio_fijo: dict[tuple, np.ndarray] = {}          # (motor, voz de referencia, voz, texto) → PCM int16 a 8 kHz


def _clave_audio(texto: str, voz: str) -> tuple:
    return (config.TTS_MOTOR, config.TTS_REF_WAV, voz, texto)


def registrar_frases_fijas(carta) -> list[str]:
    """Apunta qué frases se pueden reutilizar. Devuelve las de esta carta (para sintetizarlas por adelantado)."""
    import agent_local
    frases = [_FRASE_ERROR, _FRASE_NO_ENTENDIDO, _FRASE_SIGUE_AHI, _FRASE_COLGAR_SILENCIO, *agent_local.frases_fijas()]
    if config.SALUDO_FIJO:
        frases = agent_local.AgenteLocal(carta).saludos_fijos() + frases
    _frases_fijas.update(frases)
    return frases


async def _sintetizar(texto: str, voz: str):
    """Trozos de PCM a 8 kHz de `texto`. Las frases fijas salen de la caché (sin esperar al TTS) y, si aún no están,
    se guardan al terminar de sintetizarlas, siempre que el motor las haya dado enteras."""
    if not config.TTS_CACHE_FRASES or texto not in _frases_fijas:
        async with contextlib.aclosing(sintetizar_pcm_8k_stream(texto, voz)) as trozos:
            async for pcm in trozos:
                yield pcm
        return
    clave = _clave_audio(texto, voz)
    guardado = _audio_fijo.get(clave)
    if guardado is not None:
        yield guardado
        return
    partes: list[np.ndarray] = []
    async with contextlib.aclosing(sintetizar_pcm_8k_stream(texto, voz)) as trozos:
        async for pcm in trozos:
            partes.append(pcm)
            yield pcm
    # Solo se llega aquí si quien consume no cortó (barge-in). No se guarda un audio cortado ni el de respaldo (Edge-TTS)
    if partes and tts_pcm.ultima_sintesis_ok:
        _audio_fijo[clave] = np.concatenate(partes)


async def precalentar_frases(carta, imprimir=print) -> int:
    """Sintetiza por adelantado las frases fijas de la carta. Devuelve cuántas quedan en memoria."""
    if not config.TTS_CACHE_FRASES:
        return 0
    voz = carta.agente.get("voz_edge_tts", "es-ES-ElviraNeural")
    t0 = time.time()
    frases = registrar_frases_fijas(carta)
    for frase in frases:
        try:
            async for _ in _sintetizar(frase, voz):
                pass
        except Exception as exc:
            imprimir(f"  Aviso: no se pudo sintetizar «{frase[:40]}» ({type(exc).__name__}: {exc})")
    listas = sum(1 for f in frases if _clave_audio(f, voz) in _audio_fijo)
    imprimir(f"Frases fijas: {listas}/{len(frases)} sintetizadas en {time.time() - t0:.1f}s (muletillas y saludo sin espera de TTS)")
    return listas


class _Voz:
    """¿Hay voz en este bloque de audio? Silero VAD, o umbral de energía RMS si no está disponible."""

    def __init__(self, usar_vad: bool, umbral: float):
        self._vad = vad.DetectorVoz() if usar_vad else None
        self._umbral = umbral
        self._ultima = False

    def reset(self):
        if self._vad:
            self._vad.reset()
        self._ultima = False

    def push(self, chunk: np.ndarray) -> bool:
        if self._vad is None:
            rms = float(np.sqrt(np.mean((chunk.astype(np.float32) / 32768.0) ** 2)))
            return rms > config.SILENCE_THRESHOLD
        probs = self._vad.push(chunk)
        if probs:  # un bloque de 20 ms no siempre completa una ventana de 32 ms: se conserva el último veredicto
            self._ultima = max(probs) >= self._umbral
        return self._ultima


def _usar_vad() -> bool:
    return config.VOIP_VAD == "silero" and vad.disponible()


class _Endpointer:
    """Detecta turnos de habla sobre el audio de 8 kHz (Silero VAD, o energía RMS como respaldo)."""

    def __init__(self):
        self._voz = _Voz(_usar_vad(), config.VOIP_VAD_THRESHOLD)
        self._pre: deque[np.ndarray] = deque(maxlen=_PRE_ROLL_CHUNKS)
        self.cerro_con_borrador = False   # el último turno devuelto por push() tenía un borrador vigente
        self.ultima_habla_s = 0.0         # voz (s) del último turno descartado por corto
        self.descartado_corto = False     # se cerró un turno con voz demasiado corta para transcribirla (lo apaga quien lo lee)
        self.reset()

    @property
    def hablando(self) -> bool:
        return self._hablando

    def reset(self):
        self._pre.clear()
        self._voz.reset()
        self._frames: list[np.ndarray] = []
        self._hablando = False
        self._silencio = 0.0
        self._duracion = 0.0
        self._borrador: np.ndarray | None = None   # audio para la transcripción anticipada, aún sin recoger
        self.borrador_vigente = False              # hay un borrador y el cliente no ha vuelto a hablar desde entonces

    def tomar_borrador(self) -> np.ndarray | None:
        """Audio del turno hasta ahora, una sola vez, cuando el cliente lleva VOIP_STT_ANTICIPO_S callado: sirve para
        ir transcribiendo mientras se espera el resto del silencio que cierra el turno."""
        audio, self._borrador = self._borrador, None
        return audio

    def iniciar_con(self, frames: list[np.ndarray]):
        """Empieza un turno ya en marcha (el cliente interrumpió: se conserva lo que ya dijo)."""
        self.reset()
        self._hablando = True
        self._frames = list(frames)
        self._duracion = sum(len(f) for f in frames) / SR

    def push(self, chunk: np.ndarray) -> np.ndarray | None:
        """Devuelve el audio int16 del turno cuando el cliente termina de hablar."""
        seg = len(chunk) / SR
        voz = self._voz.push(chunk)

        if not self._hablando:
            if voz:
                self._hablando = True
                self._frames = list(self._pre) + [chunk]
                self._duracion = seg
                self._silencio = 0.0
            else:
                self._pre.append(chunk)
            return None

        self._frames.append(chunk)
        self._duracion += seg
        self._silencio = 0.0 if voz else self._silencio + seg
        if voz:   # sigue hablando: lo transcrito por adelantado ya no vale
            self._borrador, self.borrador_vigente = None, False

        habla_util = self._duracion - self._silencio
        if self._silencio >= config.VOIP_SILENCE_DURATION or self._duracion >= config.MAX_RECORD_SECONDS:
            audio = np.concatenate(self._frames)
            con_borrador = self.borrador_vigente
            self.reset()
            self.cerro_con_borrador = con_borrador   # el turno cerrado es el del borrador más silencio
            if habla_util >= config.VOIP_MIN_SPEECH:
                return audio
            # Muy corto para mandarlo al STT, pero era voz (un "sí" seco suele quedarse aquí): que se le vuelva a preguntar
            self.descartado_corto = habla_util >= _HABLA_MIN_REPREGUNTA_S
            self.ultima_habla_s = habla_util
            return None
        anticipo = config.VOIP_STT_ANTICIPO_S
        if (0 < anticipo < config.VOIP_SILENCE_DURATION and not self.borrador_vigente
                and self._silencio >= anticipo and habla_util >= config.VOIP_MIN_SPEECH):
            self._borrador, self.borrador_vigente = np.concatenate(self._frames), True
        return None


class _BargeIn:
    """Detecta que el cliente habla por encima del agente: voz continuada, con umbral alto para no confundirla con eco."""

    def __init__(self):
        self._voz = _Voz(_usar_vad(), config.VOIP_BARGE_IN_THRESHOLD)
        self._pre: deque[np.ndarray] = deque(maxlen=_PRE_ROLL_CHUNKS)
        self.reset()

    def reset(self):
        self._pre.clear()
        self._voz.reset()
        self._frames: list[np.ndarray] = []
        self._seg = 0.0

    def push(self, chunk: np.ndarray) -> list[np.ndarray] | None:
        """Devuelve el audio desde que empezó a hablar cuando la voz lleva el tiempo mínimo seguido."""
        if self._voz.push(chunk):
            self._frames.append(chunk)
            self._seg += len(chunk) / SR
            if self._seg >= config.VOIP_BARGE_IN_SEG:
                frames = list(self._pre) + self._frames
                self.reset()
                return frames
        else:
            if self._frames:  # una pausa rompe la racha: no era una interrupción
                self._pre.extend(self._frames)
                self._frames, self._seg = [], 0.0
            self._pre.append(chunk)
        return None


def _medir_tts(tiempos: dict, t_tts: float, audio_s: float):
    """Acumula por turno: nº de frases, tiempo total de síntesis, audio generado y velocidad (rtf < 1 = más rápido que el tiempo real)."""
    tiempos["tts_n_frases"] = tiempos.get("tts_n_frases", 0) + 1
    tiempos["tts_total_s"] = tiempos.get("tts_total_s", 0.0) + t_tts
    tiempos["tts_audio_s"] = tiempos.get("tts_audio_s", 0.0) + audio_s
    tiempos["tts_rtf"] = tiempos["tts_total_s"] / tiempos["tts_audio_s"]
    if config.TTS_MOTOR == "chatterbox":
        import tts_chatterbox
        gpu = tts_chatterbox.ultimas_metricas.get("proceso_s")
        if gpu is not None:   # solo con el servidor clásico (/tts); en streaming no hay un tiempo de GPU separado
            tiempos["tts_gpu_s"] = tiempos.get("tts_gpu_s", 0.0) + gpu


def _b64(datos: bytes) -> str:
    return base64.b64encode(datos).decode()


async def atender_llamada_local(ws, carta, colgar, transferir=None) -> None:
    """
    ws: WebSocket de Telnyx ya aceptado.
    colgar: corutina(call_control_id, account_sid) que cuelga la llamada.
    transferir: corutina(call_control_id, account_sid) -> bool que pasa la llamada a una persona (None = sin transferencia).
    """
    # Si los motores locales ya están llenos, esta llamada va a la nube (nube.py). Las tareas e hilos que se crean
    # dentro heredan el estado (ContextVar), así STT y TTS saben de qué llamada son.
    llamada_nube = nube.empezar_llamada()
    try:
        await _atender_llamada_local(ws, carta, colgar, transferir, llamada_nube)
    finally:
        nube.terminar_llamada(llamada_nube)


async def _atender_llamada_local(ws, carta, colgar, transferir, llamada_nube: nube.EstadoLlamada) -> None:
    await asyncio.to_thread(carta.refrescar)   # carta del SaaS al día al descolgar (red: fuera del bucle de audio)
    agente = AgenteLocal(carta, transferencia=transferir is not None)
    registro = RegistroLlamada()
    voz = carta.agente.get("voz_edge_tts", "es-ES-ElviraNeural")
    # Sin initial_prompt: con nombres de plato Whisper los "alucina" si el audio es dudoso, y con
    # large-v3-turbo un prompt corto tampoco mejoró en la prueba (WER 3,8 % con prompt vs 2,5 % sin él).
    hotwords = ""
    platos = stt.hotwords_de_carta(carta)  # para corregir nombres mal oídos tras transcribir
    stt.fijar_contexto(carta)              # nombres que Qwen3-ASR usa como pista (solo con --stt qwen3asr)
    endpointer = _Endpointer()
    barge_in = _BargeIn()

    registrar_frases_fijas(carta)
    turnos: asyncio.Queue = asyncio.Queue()   # (audio int16 a 8 kHz, transcripción anticipada o None)
    stt_turno = asyncio.Lock()   # una transcripción a la vez (un borrador descartado puede seguir en marcha)
    anticipada: dict = {"tarea": None}   # transcripción en curso del borrador del turno que se está cerrando

    async def transcribir(audio_8k: np.ndarray) -> dict:
        """Transcribe en un hilo. Devuelve texto, el audio a 16 kHz y los tiempos (del motor y, si lo hay, de su servidor)."""
        audio_16k = resample(audio_8k, SR, 16000).astype(np.float32) / 32768.0
        async with stt_turno:
            t0 = time.time()
            texto = await asyncio.to_thread(stt.transcribir, audio_16k, hotwords, platos)
            r = {"texto": texto, "audio_16k": audio_16k, "proceso_s": time.time() - t0}
            # motores en servidor aparte: GPU vs red (no si este turno lo transcribió Deepgram)
            if config.STT_MOTOR in ("nemotron", "qwen3asr") and llamada_nube.stt_usado == config.STT_MOTOR:
                import stt_nemotron
                m = stt_nemotron.ultimas_metricas if config.STT_MOTOR == "nemotron" else stt.ultimas_metricas
                r["gpu_s"], r["red_s"] = m.get("proceso_s"), m.get("red_s")
        return r

    def descartar_anticipada():
        tarea, anticipada["tarea"] = anticipada["tarea"], None
        if tarea is not None:   # el hilo del STT no se puede parar: se deja acabar y se ignora lo que dé
            tarea.add_done_callback(lambda t: t.cancelled() or t.exception())
    inicio = asyncio.Event()     # llegó el evento "start" de Telnyx
    ocupado = asyncio.Event()    # agente pensando/hablando: se ignora el audio entrante (salvo barge-in)
    interrumpido = asyncio.Event()  # el cliente ha hablado por encima del agente: se corta lo que queda por decir
    estado = {"call_control_id": None, "account_sid": None, "agente_termino": False, "transferir": False,
              "hubo_error": False, "t_turno": None, "tiempos": {}, "barge_in_desde": 0.0,
              # Repreguntas: último momento con actividad (el agente acabó de hablar o el cliente habló), si lo último que
              # dijo el cliente no se entendió, y cuántas repreguntas seguidas van sin oírle nada
              "actividad": time.monotonic(), "no_entendido": False, "repreguntas": 0}

    reproduccion = {"fin": 0.0}  # instante (monotonic) en que acabará de sonar todo el audio ya enviado

    async def enviar(texto: str):
        """Sintetiza en streaming y envía a Telnyx cada trozo según sale, sin esperar a que suene:
        Telnyx encola el audio y lo reproduce en orden."""
        t0 = time.time()
        if interrumpido.is_set():
            return
        audio_s = 0.0
        t_primer_audio = None
        paso = SR * _CHUNK_ENVIO_SEG
        de_cache = config.TTS_CACHE_FRASES and _clave_audio(texto, voz) in _audio_fijo
        async with contextlib.aclosing(_sintetizar(texto, voz)) as trozos:
            async for pcm in trozos:
                if not len(pcm) or interrumpido.is_set():  # puede haber interrumpido mientras se sintetizaba
                    return
                if t_primer_audio is None:
                    t_primer_audio = time.time() - t0
                    log(f"TTS: primer audio a los {t_primer_audio:.2f}s" + (" (frase fija, ya sintetizada)" if de_cache else ""))
                    if estado["t_turno"]:
                        t = estado["tiempos"]
                        t["tts_primera_frase_s"] = t["tts_ttfa_s"] = t_primer_audio
                        t["latencia_total_s"] = time.time() - estado["t_turno"]
                        # Lo que oye el cliente: el silencio que hubo que esperar para cerrar su turno + el procesado
                        t["latencia_percibida_s"] = t["latencia_total_s"] + config.VOIP_SILENCE_DURATION
                        otros = t["latencia_total_s"] - sum(t.get(k) or 0.0 for k in ("stt_s", "llm_primera_frase_s", "tts_primera_frase_s"))
                        t["sobrecarga_s"] = max(otros, 0.0)   # cola de hilos, resample, cambios de contexto...
                        log(f"LATENCIA: {t['latencia_total_s']:.2f}s desde que el cliente calla hasta el primer audio "
                            f"({t['latencia_percibida_s']:.2f}s contando el silencio de cierre)")
                        estado["t_turno"] = None
                audio_s += len(pcm) / SR
                datos = ulaw_encode(pcm)
                reproduccion["fin"] = max(time.monotonic(), reproduccion["fin"]) + len(pcm) / SR
                for i in range(0, len(datos), paso):
                    if interrumpido.is_set():
                        return
                    await ws.send_text(json.dumps({"event": "media", "media": {"payload": _b64(datos[i:i + paso])}}))
        if audio_s:
            t_tts = time.time() - t0
            _medir_tts(estado["tiempos"], t_tts, audio_s)
            if de_cache:
                estado["tiempos"]["tts_frases_cache"] = estado["tiempos"].get("tts_frases_cache", 0) + 1
            log(f"TTS {t_tts:.2f}s para {audio_s:.1f}s de audio (x{t_tts / audio_s:.2f} tiempo real)")

    async def esperar_reproduccion():
        """Antes de volver a escuchar o colgar hay que dejar que termine de sonar lo enviado (o que el cliente interrumpa)."""
        restante = reproduccion["fin"] - time.monotonic()
        if restante <= 0:
            return
        try:
            await asyncio.wait_for(interrumpido.wait(), timeout=restante)
        except asyncio.TimeoutError:
            pass

    def puede_interrumpir() -> bool:
        """Solo mientras suena el audio del agente, y no en la despedida de un pedido ya registrado ni al transferir."""
        ahora = time.monotonic()
        return (config.VOIP_BARGE_IN and ocupado.is_set() and estado["barge_in_desde"] <= ahora < reproduccion["fin"]
                and not agente.pedido_confirmado and not agente.transferencia_solicitada)

    async def interrumpir(frames: list[np.ndarray]):
        log("BARGE-IN: el cliente interrumpe al agente")
        interrumpido.set()
        reproduccion["fin"] = 0.0
        try:  # Telnyx descarta el audio que tuviera en cola
            await ws.send_text(json.dumps({"event": "clear"}))
        except Exception as exc:
            log(f"no se pudo enviar clear a Telnyx: {exc}")
        endpointer.iniciar_con(frames)  # lo que ya dijo cuenta como el principio de su siguiente turno
        ocupado.clear()

    def devolver_la_palabra():
        """Fin del turno del agente: se vuelve a escuchar, salvo que el cliente ya esté hablando (barge-in)."""
        estado["actividad"] = time.monotonic()   # el plazo para repreguntar cuenta desde que el agente calla
        if interrumpido.is_set():
            interrumpido.clear()
            return
        endpointer.reset()
        ocupado.clear()

    async def hablar(texto: str):
        await enviar(texto)
        await esperar_reproduccion()

    async def responder(texto_cliente: str) -> str:
        """El modelo genera en un hilo; cada frase completa se sintetiza y se envía según llega."""
        loop = asyncio.get_running_loop()
        cola: asyncio.Queue = asyncio.Queue()
        cancelar = threading.Event()
        t0 = time.time()

        def productor():
            try:
                for frase in agente.chat_stream(texto_cliente, cancelar):
                    loop.call_soon_threadsafe(cola.put_nowait, frase)
            except Exception as exc:
                loop.call_soon_threadsafe(cola.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(cola.put_nowait, None)

        tarea = asyncio.create_task(asyncio.to_thread(productor))
        frases: list[str] = []
        try:
            while True:
                siguiente = asyncio.ensure_future(cola.get())
                corte = asyncio.ensure_future(interrumpido.wait())
                hecho, _ = await asyncio.wait({siguiente, corte}, return_when=asyncio.FIRST_COMPLETED)
                if corte in hecho:
                    siguiente.cancel()
                    log("generación cortada por barge-in")
                    break
                corte.cancel()
                item = siguiente.result()
                if item is None:
                    break
                if isinstance(item, Exception):
                    print(f"{Fore.RED}[voip-local] Error del modelo: {item}{Style.RESET_ALL}")
                    if frases:
                        continue  # ya se ha dicho algo: no añadir una disculpa a media frase
                    item = _FRASE_ERROR
                if not frases:
                    estado["tiempos"]["llm_primera_frase_s"] = time.time() - t0   # incluye pre-fetch, petición, ttft y la frase entera
                    log(f"1.ª frase lista a los {time.time() - t0:.2f}s")
                frases.append(item)
                print(f"{Fore.BLUE}Agente:{Style.RESET_ALL} {item}")
                await enviar(item)
        finally:
            cancelar.set()
            await tarea
        estado["tiempos"]["respuesta_completa_s"] = time.time() - t0
        for k, v in (getattr(agente, "metricas_turno", None) or {}).items():   # ttft, tokens, tok/s, tools...
            if v is not None:
                estado["tiempos"][k] = v
        log(f"respuesta completa generada y enviada en {time.time() - t0:.2f}s")
        await esperar_reproduccion()
        return " ".join(frases)

    t_inicio = time.time()

    def log(texto: str):
        print(f"[voip-local +{time.time() - t_inicio:5.1f}s] {texto}")
        registro.evento(texto)

    if llamada_nube.stt_nube or llamada_nube.tts_nube:
        en_nube = " y ".join(n for n, si in (("STT (Deepgram)", llamada_nube.stt_nube), ("TTS (Cartesia)", llamada_nube.tts_nube)) if si)
        log(f"RESPALDO EN LA NUBE: {en_nube} para toda la llamada ({'; '.join(llamada_nube.motivos)})")

    async def recibir():
        async for raw in ws.iter_text():
            msg = json.loads(raw)
            evento = msg.get("event")

            if evento not in ("media", "start"):
                log(f"evento Telnyx: {raw[:400]}")

            if evento == "start":
                inicio_msg = msg.get("start", {})
                estado["call_control_id"] = inicio_msg.get("call_control_id") or inicio_msg.get("callControlId")
                estado["account_sid"] = inicio_msg.get("user_id")  # = AccountSid del webhook (API TeXML)
                agente.telefono_cliente = inicio_msg.get("from")
                registro.datos["telefono"], registro.datos["destino"] = inicio_msg.get("from"), inicio_msg.get("to")
                fmt = inicio_msg.get("media_format") or {}
                log(f"start: media_format={fmt} call_control_id={'sí' if estado['call_control_id'] else 'NO'} "
                    f"desde={inicio_msg.get('from')}")
                if fmt.get("encoding") != "PCMU":
                    log(f"AVISO: Telnyx envía {fmt.get('encoding')} pero este código decodifica PCMU (μ-law): el audio del cliente saldrá corrupto")
                inicio.set()

            elif evento == "media":
                media = msg.get("media", {})
                if media.get("track") == "outbound" or not media.get("payload"):
                    continue
                pcm = ulaw_decode(base64.b64decode(media["payload"]))
                if ocupado.is_set():
                    if puede_interrumpir():
                        frames = barge_in.push(pcm)
                        if frames is not None:
                            await interrumpir(frames)
                    else:
                        barge_in.reset()
                    continue
                audio = endpointer.push(pcm)
                if endpointer.hablando:
                    estado["actividad"] = time.monotonic()
                    estado["no_entendido"] = False
                if endpointer.descartado_corto:
                    endpointer.descartado_corto = False
                    estado["actividad"] = time.monotonic()
                    estado["no_entendido"] = True
                    log(f"voz demasiado corta para transcribir ({endpointer.ultima_habla_s:.2f}s < VOIP_MIN_SPEECH="
                        f"{config.VOIP_MIN_SPEECH}s): se le volverá a preguntar si no dice nada más")
                if audio is not None:
                    estado["t_turno"] = time.time()
                    ocupado.set()
                    tarea = anticipada["tarea"] if endpointer.cerro_con_borrador else None
                    if tarea is not None:
                        anticipada["tarea"] = None
                    else:
                        descartar_anticipada()
                    turnos.put_nowait((audio, tarea))
                    continue
                if anticipada["tarea"] is not None and not endpointer.borrador_vigente:
                    descartar_anticipada()   # el cliente siguió hablando (o era ruido): ese borrador ya no sirve
                borrador = endpointer.tomar_borrador()
                if borrador is not None:
                    descartar_anticipada()
                    anticipada["tarea"] = asyncio.create_task(transcribir(borrador))

            elif evento == "stop":
                break
        log("Telnyx cerró el stream (stop o websocket cerrado)")

    async def conversar():
        await inicio.wait()

        ocupado.set()
        estado["tiempos"] = {}
        saludo = await asyncio.to_thread(agente.saludo_inicial)
        print(f"{Fore.BLUE}Agente:{Style.RESET_ALL} {saludo}")
        estado["tiempos"]["llm_saludo_s"] = getattr(agente, "metricas_saludo_s", None)
        # Al principio de la llamada el cancelador de eco de la línea aún no se ha ajustado y la propia voz del agente
        # vuelve por el audio entrante (Whisper la transcribe como "Gracias."): no se deja interrumpir el arranque del saludo
        estado["barge_in_desde"] = time.monotonic() + config.VOIP_BARGE_IN_GRACIA_S
        await hablar(saludo)
        registro.turno("(llamada entrante)", saludo, estado["tiempos"], [])
        ultima_respuesta = saludo
        devolver_la_palabra()

        async def siguiente_turno():
            """Espera el siguiente turno del cliente. None = toca repreguntar (calla, o habló y no se le entendió)."""
            while True:
                try:
                    return await asyncio.wait_for(turnos.get(), timeout=0.25)
                except asyncio.TimeoutError:
                    pass
                plazo = config.VOIP_REPREGUNTA_NO_ENTENDIDO_S if estado["no_entendido"] else config.VOIP_REPREGUNTA_S
                if (config.VOIP_REPREGUNTA_S > 0 and not ocupado.is_set() and not endpointer.hablando
                        and turnos.empty() and time.monotonic() - estado["actividad"] >= plazo):
                    return None

        while True:
            turno = await siguiente_turno()
            if turno is None:
                no_entendido = estado["no_entendido"]
                estado["no_entendido"] = False
                if not no_entendido:
                    estado["repreguntas"] += 1
                if config.VOIP_MAX_REPREGUNTAS and estado["repreguntas"] > config.VOIP_MAX_REPREGUNTAS:
                    log(f"el cliente no responde tras {config.VOIP_MAX_REPREGUNTAS} repreguntas: se cuelga")
                    ocupado.set()
                    print(f"{Fore.BLUE}Agente:{Style.RESET_ALL} {_FRASE_COLGAR_SILENCIO}")
                    await hablar(_FRASE_COLGAR_SILENCIO)
                    registro.turno("(silencio)", _FRASE_COLGAR_SILENCIO, {}, [])
                    estado["agente_termino"] = True
                    await asyncio.sleep(_MARGEN_COLGAR_S)
                    return
                frase = frase_repregunta(estado["repreguntas"], ultima_respuesta, no_entendido)
                log(f"repregunta ({'no se le entendió' if no_entendido else 'silencio'}): {frase}")
                ocupado.set()
                estado["tiempos"] = {}
                print(f"{Fore.BLUE}Agente:{Style.RESET_ALL} {frase}")
                await hablar(frase)
                registro.turno("(no se le entendió)" if no_entendido else "(silencio)", frase, {}, [])
                devolver_la_palabra()
                continue
            audio_8k, tarea_stt = turno

            estado["tiempos"] = {}
            t_stt = time.time()
            try:
                r = None
                if tarea_stt is not None:   # ya se estaba transcribiendo desde antes de cerrar el turno
                    try:
                        r = await tarea_stt
                    except Exception as exc:
                        log(f"la transcripción anticipada falló ({type(exc).__name__}: {exc}): se repite con el turno entero")
                anticipado = r is not None
                if r is None:
                    r = await transcribir(audio_8k)
                texto, audio_16k = r["texto"], r["audio_16k"]
                t = estado["tiempos"]
                t["stt_s"] = time.time() - t_stt            # lo que el cliente espera por el STT tras cerrarse su turno
                t["stt_proceso_s"] = r["proceso_s"]         # lo que tardó de verdad el motor
                t["stt_anticipado"] = anticipado
                t["stt_audio_s"] = len(audio_16k) / 16000
                t["stt_rtf"] = r["proceso_s"] / t["stt_audio_s"]
                if "gpu_s" in r:
                    t["stt_gpu_s"], t["stt_red_s"] = r["gpu_s"], r["red_s"]
                log(f"STT {r['proceso_s']:.2f}s para {t['stt_audio_s']:.1f}s de audio ({llamada_nube.stt_usado or config.STT_MOTOR})"
                    + (f"; anticipado: solo {t['stt_s']:.2f}s de espera" if anticipado else ""))
            except Exception as exc:
                print(f"{Fore.RED}[voip-local] Error de transcripción: {exc}{Style.RESET_ALL}")
                await hablar(_FRASE_ERROR)
                devolver_la_palabra()
                continue
            if config.GUARDAR_AUDIO:
                await asyncio.to_thread(registro.guardar_audio, audio_16k, texto)
            if not texto:   # habló pero el STT no sacó nada: si no dice nada más, se le pide que lo repita
                log("el STT no devolvió texto: se le volverá a preguntar si no dice nada más")
                estado["actividad"] = time.monotonic()
                estado["no_entendido"] = True
                endpointer.reset()
                ocupado.clear()
                continue
            print(f"{Fore.GREEN}Cliente:{Style.RESET_ALL} {texto}")
            estado["repreguntas"] = 0
            estado["no_entendido"] = False

            respuesta = await responder(texto)
            ultima_respuesta = respuesta or ultima_respuesta
            registro.turno(texto, respuesta, estado["tiempos"], agente.tools_turno)

            if agente.transferencia_solicitada:
                estado["transferir"] = True
                await asyncio.sleep(_MARGEN_COLGAR_S)
                return
            # Fin fiable: pedido registrado por la tool. La despedida por texto es solo respaldo.
            # (si el cliente interrumpió, la despedida no llegó a decirse entera: no se cuelga por ella)
            if agente.pedido_confirmado or (not interrumpido.is_set() and es_despedida(respuesta)):
                estado["agente_termino"] = True
                await asyncio.sleep(_MARGEN_COLGAR_S)
                return
            devolver_la_palabra()

    t_rx = asyncio.create_task(recibir())
    t_conv = asyncio.create_task(conversar())
    try:
        await asyncio.wait({t_rx, t_conv}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        descartar_anticipada()
        for t in (t_rx, t_conv):
            if not t.done():
                t.cancel()
        for t in (t_rx, t_conv):
            try:
                await t
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                estado["hubo_error"] = True
                log(f"ERROR en la llamada: {type(exc).__name__}: {exc}")
                print(f"{Fore.RED}[voip-local] Error en la llamada: {exc}{Style.RESET_ALL}")

    # Solo se procesa un pedido registrado con confirmar_pedido (ya validado contra la carta).
    # No se reconstruye del historial: el modelo podría inventar datos que nadie confirmó.
    datos = agente.pedido_confirmado

    if estado["transferir"]:
        resultado = "transferida"
        if estado["call_control_id"] and transferir is not None:
            ok = await transferir(estado["call_control_id"], estado["account_sid"])
            log(f"transferencia a una persona (motivo: {agente.transferencia_solicitada}): {'solicitada' if ok else 'FALLÓ'}")
        else:
            log("transferencia pedida pero no hay call_control_id: no se puede transferir")
    else:
        resultado = "pedido_confirmado" if datos else ("error" if estado["hubo_error"] else "sin_pedido")
        if estado["agente_termino"] and estado["call_control_id"]:
            await colgar(estado["call_control_id"], estado["account_sid"])

    if llamada_nube.motivos:
        registro.datos["respaldo_nube"] = llamada_nube.resumen()
    hechas, anuladas = getattr(agente, "reservas_hechas", []), getattr(agente, "reservas_anuladas", [])
    if hechas or anuladas:
        registro.datos["reservas"] = {"hechas": hechas, "anuladas": anuladas}
        if resultado == "sin_pedido":
            resultado = "reserva"
    ruta_registro = registro.guardar(resultado, datos)
    if ruta_registro:
        print(f"[voip-local] Registro de la llamada: {ruta_registro}")

    if not datos:
        print(f"{Fore.YELLOW}[voip-local] Llamada terminada sin pedido confirmado: no se genera pedido.{Style.RESET_ALL}")
        return

    from conector import servidor as conector_tpv
    conector_tpv.encolar(datos)   # al TPV de la pizzería (si el conector está activado); no lanza

    from pdf_pedido import enviar_email_pedido, generar_pdf_pedido
    nombre = carta.restaurante["nombre"]
    ruta_pdf = await asyncio.to_thread(generar_pdf_pedido, datos, nombre)
    await asyncio.to_thread(enviar_email_pedido, ruta_pdf, datos, nombre)
