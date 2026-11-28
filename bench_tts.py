"""
Compara motores de TTS en streaming con las mismas frases: tiempo hasta el primer audio (ttfa), tiempo total,
duración del audio y rtf (< 1 = más rápido que el tiempo real). Guarda los WAV para escucharlos.

  py bench_tts.py                                  # todos los locales (piper, kokoro, edge)
  py bench_tts.py --tts piper kokoro qwen3 xtts    # los que quieras (los de WSL se arrancan solos y se apagan al terminar)
  py bench_tts.py --tts all --repeticiones 5
  py bench_tts.py --tts qwen3 --texto "Son doce euros con cincuenta."

Resultados: tabla en pantalla, muestras_tts/stream_<motor>_<n>.wav y bench_tts_resultados.json
"""
import argparse
import asyncio
import json
import os
import statistics
import sys
import wave

import numpy as np

import config
import tts_pcm
import tts_stream
from tts import limpiar_texto_para_voz

FRASES = [
    "Hola, buenas noches, Pizzería Prueba. ¿En qué puedo ayudarle?",                                   # saludo
    "Perfecto, una pizza margarita grande. ¿Algo más?",                                                  # corta
    "Son una pizza cuatro quesos y dos refrescos, en total quince euros con cincuenta, "
    "¿lo quiere para recoger o a domicilio?",                                                            # larga, con precio
]
_DIR = os.path.dirname(os.path.abspath(__file__))


def _guardar(ruta: str, pcm: np.ndarray, sr: int):
    with wave.open(ruta, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


async def _medir(motor: str, frases: list[str], reps: int, guardar: bool) -> list[dict]:
    filas = []
    for i, frase in enumerate(frases):
        texto = tts_pcm.normalizar_precios_para_voz(limpiar_texto_para_voz(frase))
        for r in range(reps):
            trozos, sr = [], 0
            async for pcm, sr in tts_stream.stream_pcm(texto, motor):
                trozos.append(pcm)
            m = dict(tts_stream.ultimas_metricas)
            m["frase"] = i
            filas.append(m)
            if guardar and r == 0 and trozos:
                _guardar(os.path.join(_DIR, "muestras_tts", f"stream_{motor}_{i + 1}.wav"), np.concatenate(trozos), sr)
    return filas


def _mediana(filas, clave):
    v = [f[clave] for f in filas if f.get(clave) is not None]
    return statistics.median(v) if v else float("nan")


async def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tts", nargs="+", default=list(tts_stream.LOCALES),
                    help=f"motores ({', '.join(config.MOTORES_TTS)}) o 'all'")
    ap.add_argument("--repeticiones", type=int, default=3)
    ap.add_argument("--texto", default=None, help="una frase propia en lugar de las de prueba")
    ap.add_argument("--no-guardar", action="store_true")
    a = ap.parse_args()
    motores = list(config.MOTORES_TTS) if a.tts == ["all"] else a.tts
    frases = [a.texto] if a.texto else FRASES
    os.makedirs(os.path.join(_DIR, "muestras_tts"), exist_ok=True)

    resultados = {}
    for motor in motores:
        if motor not in config.MOTORES_TTS:
            print(f"{motor}: motor desconocido")
            continue
        print(f"\n=== {motor}")
        config.TTS_MOTOR = motor
        try:
            await tts_stream.preparar(motor, lambda t: print(t))
            filas = await _medir(motor, frases, a.repeticiones, not a.no_guardar)
            resultados[motor] = filas
        except Exception as exc:
            print(f"  FALLÓ: {type(exc).__name__}: {str(exc)[:300]}")
        finally:
            tts_stream.detener_servidores()   # libera la VRAM antes del siguiente

    print(f"\n{'motor':<12}{'1er audio (ms)':>16}{'mín':>8}{'total (s)':>11}{'audio (s)':>11}{'rtf':>7}{'trozos':>8}")
    for motor, filas in resultados.items():
        ttfa = [f["ttfa_s"] * 1000 for f in filas if f.get("ttfa_s") is not None]
        print(f"{motor:<12}{statistics.median(ttfa):>16.0f}{min(ttfa):>8.0f}{_mediana(filas, 'total_s'):>11.2f}"
              f"{_mediana(filas, 'audio_s'):>11.1f}{_mediana(filas, 'rtf'):>7.2f}{_mediana(filas, 'chunks'):>8.0f}")
    print("\n(medianas de todas las frases y repeticiones; la 1ª síntesis tras arrancar no cuenta: se calienta antes)")
    with open(os.path.join(_DIR, "bench_tts_resultados.json"), "w", encoding="utf-8") as f:
        json.dump(resultados, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
