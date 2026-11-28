"""
Genera voces de referencia con Qwen3-TTS 1.7B-VoiceDesign a partir de una descripción (sin grabar a nadie).

Cada semilla da una voz distinta que encaja con la descripción: se generan varias, las escuchas y la que más te guste
se pone como referencia de la voz clonada (qwen3v / qwen3vs) en el .env:
    TTS_REF_WAV=tts_voces/diseno/voz_03.wav
    TTS_REF_TEXTO=        (vacío: se usa el .txt que se guarda al lado)

Uso, desde la carpeta del proyecto y con el servidor de llamadas parado (para que haya VRAM libre):
    python3 servers/generar_voz.py                    # 6 voces con la descripción por defecto
    python3 servers/generar_voz.py -n 10 --semilla 100
    python3 servers/generar_voz.py --descripcion "Mujer de Valladolid, unos 40 años, voz grave y tranquila..."

La primera vez descarga el modelo (~4 GB). El servidor se apaga al terminar.
"""
import argparse
import asyncio
import os
import sys
import time

_PROYECTO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROYECTO)

import httpx  # noqa: E402

import tts_stream  # noqa: E402

MOTOR = "qwen3vd"

DESCRIPCION = (
    "Mujer española de unos 35 años, de Madrid, con acento castellano peninsular neutro, nada latinoamericano: "
    "pronuncia la z y la c como en España. Voz cálida, clara y serena, ritmo pausado y natural, como una dependienta "
    "con experiencia atendiendo el teléfono de una pizzería. Amable pero profesional, sin emoción exagerada ni gritos."
)

# 15-20 s con lo que dirá en las llamadas: saludo, precio, pregunta y confirmación (la referencia marca el tono de todo)
TEXTO = (
    "Hola, buenas tardes, pizzería Atracón, le atiende María. Sí, claro, se la preparo ahora mismo. "
    "Serían doce euros con cincuenta. ¿La recoge en el local o se la llevamos a domicilio? "
    "Perfecto, pues en unos veinte minutos la tiene en casa. Muchas gracias, que aproveche."
)


async def _arrancar_servidor(espera_max_s: float = 1200):
    if await tts_stream._responde(MOTOR):
        return
    import arranque
    arranque._descargar_ollama_local()
    print(f"Arrancando Qwen3-TTS VoiceDesign (la primera vez descarga el modelo; log tts_server_{MOTOR}.log)...")
    tts_stream._lanzar_servidor(MOTOR)
    t0 = time.time()
    while not await tts_stream._responde(MOTOR):
        if tts_stream._procesos[MOTOR].poll() is not None:
            raise SystemExit(f"El servidor se cerró al arrancar: mira tts_server_{MOTOR}.log "
                             "(si pone 'out of memory', para el servidor de llamadas y vuelve a probar)")
        if time.time() - t0 > espera_max_s:
            raise SystemExit(f"El servidor no estuvo listo en {espera_max_s:.0f}s: mira tts_server_{MOTOR}.log")
        await asyncio.sleep(2)
    print(f"Servidor listo en {time.time() - t0:.0f}s")


async def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-n", type=int, default=6, help="cuántas voces generar (una por semilla)")
    p.add_argument("--semilla", type=int, default=1, help="primera semilla (cambiándola salen voces nuevas)")
    p.add_argument("--descripcion", default=DESCRIPCION, help="cómo es la voz (en español o inglés)")
    p.add_argument("--texto", default=TEXTO, help="lo que dice en la grabación de referencia")
    p.add_argument("--salida", default="tts_voces/diseno", help="carpeta, relativa al proyecto")
    args = p.parse_args()

    carpeta = os.path.join(_PROYECTO, args.salida)
    os.makedirs(carpeta, exist_ok=True)
    await _arrancar_servidor()
    url = tts_stream.url_de(MOTOR) + "/v1/audio/speech"
    async with httpx.AsyncClient(timeout=300) as http:
        for semilla in range(args.semilla, args.semilla + args.n):
            cuerpo = {"model": tts_stream._VLLM_OMNI[MOTOR], "input": args.texto, "language": "Spanish",
                      "task_type": "VoiceDesign", "instructions": args.descripcion,
                      "response_format": "wav", "seed": semilla}
            t0 = time.time()
            r = await http.post(url, json=cuerpo)
            if r.status_code != 200:
                raise SystemExit(f"HTTP {r.status_code}: {r.text[:300]}")
            wav = os.path.join(carpeta, f"voz_{semilla:02d}.wav")
            with open(wav, "wb") as f:
                f.write(r.content)
            with open(os.path.splitext(wav)[0] + ".txt", "w", encoding="utf-8") as f:
                f.write(args.texto)
            print(f"  {os.path.relpath(wav, _PROYECTO)}  ({time.time() - t0:.1f}s)")

    print(f"\nEscúchalas (p. ej. aplay {args.salida}/voz_01.wav) y pon la elegida en el .env:\n"
          f"  TTS_REF_WAV={args.salida}/voz_XX.wav\n  TTS_REF_TEXTO=")


if __name__ == "__main__":
    asyncio.run(main())
