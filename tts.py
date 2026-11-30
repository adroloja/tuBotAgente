import re
import asyncio
import contextlib
import tempfile
import os
import edge_tts
import pygame
import config

_RE_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)
_RE_BOLD = re.compile(r"\*\*(.+?)\*\*")
_RE_HEADER = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_RE_JSON_BLOCK = re.compile(r"```json.*?```", re.DOTALL)
_RE_CODE_BLOCK = re.compile(r"```.*?```", re.DOTALL)

# Emojis y símbolos: el TTS los lee en voz alta ("carita feliz con ojos sonrientes")
_RE_EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿️‍]+")

_mixer_iniciado = False
_aviso_piper_mostrado = False


def _init_mixer():
    global _mixer_iniciado
    if not _mixer_iniciado:
        pygame.mixer.init()
        _mixer_iniciado = True


def limpiar_texto_para_voz(texto: str) -> str:
    texto = _RE_THINK.sub("", texto)
    texto = _RE_JSON_BLOCK.sub("", texto)
    texto = _RE_CODE_BLOCK.sub("", texto)
    texto = _RE_BOLD.sub(r"\1", texto)
    texto = _RE_HEADER.sub("", texto)
    texto = _RE_EMOJI.sub("", texto)
    texto = re.sub(r"\s+", " ", texto)
    return texto.strip()


async def _reproducir(ruta: str):
    """Reproduce un fichero de audio con pygame y espera a que termine."""
    _init_mixer()
    try:
        pygame.mixer.music.load(ruta)
        pygame.mixer.music.play()
        while pygame.mixer.music.get_busy():
            await asyncio.sleep(0.05)
    finally:
        pygame.mixer.music.stop()


async def _hablar_stream(texto_limpio: str, voz: str) -> bool:
    """Habla por los altavoces en streaming: cada trozo suena según lo produce el motor. False si no hubo audio (usa Edge-TTS)."""
    global _aviso_piper_mostrado
    import sounddevice as sd
    import tts_pcm
    import tts_stream
    salida = None
    try:
        async with contextlib.aclosing(
                tts_stream.stream_pcm(tts_pcm.normalizar_precios_para_voz(texto_limpio), voz=voz)) as trozos:
            async for pcm, sr in trozos:
                if salida is None:
                    salida = sd.OutputStream(samplerate=sr, channels=1, dtype="int16")
                    salida.start()
                await asyncio.to_thread(salida.write, pcm.reshape(-1, 1))
        if salida is not None:
            await asyncio.to_thread(salida.stop)   # stop() espera a que suene lo que queda en el buffer
        m = tts_stream.ultimas_metricas
        if m.get("ttfa_s") is not None:
            # total_s incluye lo que tarda en sonar (el altavoz frena al generador), así que aquí no se muestra el rtf
            print(f"  [tts {m['motor']}] primer audio {1000 * m['ttfa_s']:.0f} ms ({m['audio_s']:.1f}s de audio)")
        return salida is not None
    except Exception as exc:
        if salida is not None:   # ya se oyó parte: no repetir con otra voz
            print(f"[tts] {config.TTS_MOTOR} se cortó a mitad ({type(exc).__name__}: {str(exc)[:150]})")
            return True
        if not _aviso_piper_mostrado:
            print(f"[tts] {config.TTS_MOTOR} falló ({type(exc).__name__}: {str(exc)[:150]}): uso Edge-TTS")
            _aviso_piper_mostrado = True
        return False
    finally:
        if salida is not None:
            salida.close()


async def hablar(texto: str, voz: str = "es-ES-ElviraNeural"):
    texto_limpio = limpiar_texto_para_voz(texto)
    if not texto_limpio:
        return

    if config.TTS_MOTOR != "edge" and await _hablar_stream(texto_limpio, voz):
        return

    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
        ruta_tmp = tmp.name

    try:
        import tts_pcm
        comunicar = edge_tts.Communicate(tts_pcm.normalizar_precios_para_voz(texto_limpio), voz)
        await comunicar.save(ruta_tmp)
        await _reproducir(ruta_tmp)
    finally:
        try:
            os.unlink(ruta_tmp)
        except OSError:
            pass
