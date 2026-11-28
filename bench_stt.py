"""
Compara motores de STT con TUS audios (acento real, línea telefónica real).

1. Graba llamadas con GUARDAR_AUDIO=true: crea llamadas/audio/<llamada>/turno_NN.wav y un turno_NN.txt con lo que
   entendió el motor en vivo.
2. Corrige a mano los .txt con lo que el cliente DIJO de verdad (la referencia). Si no corriges un .txt, cuenta como
   correcto lo que puso el motor en vivo, y eso sesga el resultado a su favor: corrige todos los que uses.
3. Ejecuta:
     py bench_stt.py llamadas/audio --motores whisper:large-v3-turbo whisper:large-v3 nemotron
     py bench_stt.py llamadas/audio --motores whisper:large-v3-turbo parakeet qwen3asr:0.6B qwen3asr:1.7B
   nemotron usa el servidor que esté corriendo en NEMOTRON_URL (su --chunk lo fija el servidor al arrancar).

Muestra, por audio, lo que entendió cada motor, y al final el WER (% de palabras mal; menos es mejor) y el tiempo.
La comparación no distingue mayúsculas, tildes ni puntuación; sí distingue los números ("6,50" ≠ "seis con cincuenta").
"""
import argparse
import gc
import glob
import os
import re
import sys
import time
import unicodedata
import wave

import numpy as np

import config


def _normalizar(texto: str) -> list[str]:
    t = unicodedata.normalize("NFD", texto.lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9 ]+", " ", t).split()


def _distancia(ref: list[str], hip: list[str]) -> int:
    prev = list(range(len(hip) + 1))
    for i, r in enumerate(ref, 1):
        act = [i]
        for j, h in enumerate(hip, 1):
            act.append(min(prev[j] + 1, act[j - 1] + 1, prev[j - 1] + (r != h)))
        prev = act
    return prev[-1]


def _leer_wav(ruta: str) -> np.ndarray:
    with wave.open(ruta) as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1, f"{ruta}: se esperaba WAV mono de 16 kHz"
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0


def _motor_whisper(modelo: str):
    import stt
    from faster_whisper import WhisperModel
    if config.WHISPER_DEVICE == "cuda":
        stt._registrar_dlls_cuda()
    m = WhisperModel(modelo, device=config.WHISPER_DEVICE, compute_type="float16" if config.WHISPER_DEVICE == "cuda" else "int8")

    def transcribir(audio: np.ndarray) -> str:
        segs, _ = m.transcribe(audio, language="es", vad_filter=True, without_timestamps=True, beam_size=1,
                               temperature=0.0, condition_on_previous_text=False)
        return " ".join(s.text for s in segs).strip()

    transcribir(np.zeros(16000, dtype=np.float32))   # calentar CUDA: la primera pasada no cuenta en los tiempos
    return transcribir


def _motor_nemotron():
    import stt_nemotron
    stt_nemotron.precalentar()
    return lambda audio: stt_nemotron.transcribir(audio) or ""


def _motor_parakeet():
    import stt
    stt._transcribir_parakeet(np.zeros(16000, dtype=np.float32))   # carga y calienta
    return stt._transcribir_parakeet


def _motor_qwen3asr(modelo: str):
    """Arranca (o reinicia) el servidor con ese modelo, con el mismo contexto (las pizzas) que en las llamadas."""
    import arranque
    import stt
    from carta import cargar_carta
    stt.fijar_contexto(cargar_carta(config.CARTA_JSON))
    config.STT_MOTOR = "qwen3asr"
    arranque._aplicar_stt_modelo(modelo)
    arranque.preparar_qwen3asr()
    return stt._transcribir_qwen3asr


def _crear_motor(nombre: str):
    if nombre.startswith("whisper:"):
        return _motor_whisper(nombre.split(":", 1)[1])
    if nombre == "nemotron":
        return _motor_nemotron()
    if nombre == "parakeet":
        return _motor_parakeet()
    if nombre.startswith("qwen3asr"):
        return _motor_qwen3asr(nombre.split(":", 1)[1] if ":" in nombre else config.QWEN3ASR_MODEL)
    raise SystemExit(f"Motor desconocido: {nombre}  (usa whisper:<modelo>, nemotron, parakeet o qwen3asr:<0.6B|1.7B>)")


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("carpeta", help="Carpeta con turno_NN.wav (+ turno_NN.txt de referencia), se busca recursivamente")
    ap.add_argument("--motores", nargs="+", default=["whisper:large-v3-turbo", "nemotron"])
    a = ap.parse_args()

    wavs = sorted(glob.glob(os.path.join(a.carpeta, "**", "*.wav"), recursive=True))
    casos = []
    for w in wavs:
        txt = os.path.splitext(w)[0] + ".txt"
        if os.path.exists(txt):
            ref = open(txt, encoding="utf-8").read().strip()
            if ref:
                casos.append((w, _leer_wav(w), ref))
    if not casos:
        raise SystemExit(f"No hay pares .wav/.txt con referencia en {a.carpeta}. ¿Grabaste con GUARDAR_AUDIO=true?")
    print(f"{len(casos)} audios, {sum(len(c[1]) for c in casos) / 16000:.0f} s en total\n")

    resultados: dict[str, dict] = {}
    salidas: dict[str, list[str]] = {}
    for nombre in a.motores:
        print(f"== {nombre}: cargando...", flush=True)
        try:
            motor = _crear_motor(nombre)
        except Exception as exc:
            print(f"   no disponible ({type(exc).__name__}: {exc})")
            continue
        errores = palabras = 0
        t_total = 0.0
        textos = []
        for _, audio, ref in casos:
            t0 = time.perf_counter()
            hip = motor(audio)
            t_total += time.perf_counter() - t0
            r, h = _normalizar(ref), _normalizar(hip)
            errores += _distancia(r, h)
            palabras += len(r)
            textos.append(hip)
        resultados[nombre] = {"wer": 100 * errores / max(palabras, 1), "t": t_total / len(casos), "err": errores}
        salidas[nombre] = textos
        del motor   # liberar la VRAM antes de cargar el siguiente (si no, dos modelos grandes no caben)
        gc.collect()

    for i, (ruta, _, ref) in enumerate(casos):
        print(f"\n[{os.path.relpath(ruta, a.carpeta)}]\n  REF : {ref}")
        for nombre, textos in salidas.items():
            print(f"  {nombre[:22]:<22}: {textos[i]}")

    print(f"\n{'motor':<28}{'WER %':>8}{'palabras mal':>14}{'s/audio':>10}")
    for nombre, r in sorted(resultados.items(), key=lambda kv: kv[1]["wer"]):
        print(f"{nombre:<28}{r['wer']:>8.1f}{r['err']:>14}{r['t']:>10.2f}")


if __name__ == "__main__":
    main()
