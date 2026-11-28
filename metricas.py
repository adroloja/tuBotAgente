"""
Informe de tiempos de las llamadas registradas en llamadas/*.json, agrupado por combinación de motores.

  py metricas.py                    # todas las llamadas
  py metricas.py --ultimas 5        # solo las 5 últimas
  py metricas.py --por turno        # una fila por turno en vez de agregados

Cada llamada guarda por turno (tiempos_s):
  latencia_total_s       fin del turno del cliente → primer audio enviado (lo que mide el sistema)
  latencia_percibida_s   lo anterior + el silencio que hay que esperar para dar por cerrado el turno
  stt_s / stt_rtf        transcripción (rtf = tiempo / duración del audio). stt_gpu_s y stt_red_s con Nemotron
  llm_ttft_s             petición → primer token del modelo (la espera "pura" del LLM)
  llm_primera_frase_s    hasta tener la primera frase completa lista (pre-fetch + ttft + generar la frase)
  llm_tok_s              tokens/s generando · llm_tokens_prompt/salida · llm_rondas (1 = sin herramientas)
  tools_s / prefetch_s   tiempo ejecutando herramientas y buscando platos antes de llamar al modelo
  tts_ttfa_s             petición de voz → primer trozo de audio (streaming; es lo que cuenta en la latencia)
  tts_primera_frase_s    igual que tts_ttfa_s (antes: frase completa) · tts_total_s / tts_audio_s / tts_rtf · tts_gpu_s (Chatterbox)
  sobrecarga_s           lo que no es STT + LLM + TTS: colas, hilos, resample
  respuesta_completa_s   hasta terminar de generar y enviar toda la respuesta
"""
import argparse
import glob
import json
import os
import statistics
import sys
from collections import defaultdict

import config

COLUMNAS = [
    ("latencia_percibida_s", "percibida"), ("latencia_total_s", "total"),
    ("stt_s", "stt"), ("stt_rtf", "stt rtf"), ("stt_gpu_s", "stt gpu"),
    ("prefetch_s", "prefetch"), ("llm_ttft_s", "llm ttft"), ("llm_primera_frase_s", "llm 1ª frase"),
    ("llm_tok_s", "tok/s"), ("llm_tokens_prompt", "tok in"), ("llm_rondas", "rondas"), ("tools_s", "tools"),
    ("tts_ttfa_s", "tts 1er audio"), ("tts_primera_frase_s", "tts 1ª"), ("tts_rtf", "tts rtf"), ("tts_gpu_s", "tts gpu"),
    ("sobrecarga_s", "sobrecarga"), ("respuesta_completa_s", "completa"),
]


def _cargar(carpeta: str, ultimas: int | None) -> list[dict]:
    rutas = sorted(glob.glob(os.path.join(carpeta, "*.json")))
    if ultimas:
        rutas = rutas[-ultimas:]
    llamadas = []
    for r in rutas:
        try:
            with open(r, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        d["_ruta"] = os.path.basename(r)
        llamadas.append(d)
    return llamadas


def _clave(llamada: dict) -> str:
    c = llamada.get("config", {})
    llm = c.get("llm", "?") + (f" [{c['llm_proveedor']}]" if c.get("llm_proveedor") else "")
    stt = c.get("stt") or ("whisper " + (c.get("whisper") or "").split(" ")[0])
    return f"STT={stt} | LLM={llm} | TTS={c.get('tts', '?')}"


def _turnos(llamada: dict):
    """Turnos reales del cliente (el saludo no tiene STT ni espera del cliente: se trata aparte)."""
    return [t for t in llamada.get("turnos", []) if t.get("cliente") != "(llamada entrante)"]


def _p(valores: list[float], q: float) -> float:
    ordenados = sorted(valores)
    return ordenados[min(int(round(q * (len(ordenados) - 1))), len(ordenados) - 1)]


def _fmt(v: float, clave: str) -> str:
    return f"{v:.0f}" if clave in ("llm_tokens_prompt", "llm_rondas") else f"{v:.2f}"


def informe_agregado(llamadas: list[dict]):
    grupos: dict[str, list[dict]] = defaultdict(list)
    for ll in llamadas:
        grupos[_clave(ll)].append(ll)

    for clave, lls in grupos.items():
        turnos = [t for ll in lls for t in _turnos(ll)]
        print(f"\n{clave}\n  {len(lls)} llamadas, {len(turnos)} turnos")
        print(f"  {'métrica':<14}{'n':>4}{'mediana':>10}{'p90':>8}{'máx':>8}")
        for clave_m, nombre in COLUMNAS:
            vals = [t["tiempos_s"][clave_m] for t in turnos if clave_m in t.get("tiempos_s", {})]
            if vals:
                print(f"  {nombre:<14}{len(vals):>4}{_fmt(statistics.median(vals), clave_m):>10}"
                      f"{_fmt(_p(vals, 0.9), clave_m):>8}{_fmt(max(vals), clave_m):>8}")
        saludos = [t["tiempos_s"] for ll in lls for t in ll.get("turnos", []) if t.get("cliente") == "(llamada entrante)"]
        if saludos:
            s = [x["llm_saludo_s"] for x in saludos if "llm_saludo_s" in x]
            if s:
                print(f"  saludo: LLM {statistics.median(s):.2f}s (mediana de {len(s)})")


def informe_por_turno(llamadas: list[dict]):
    cab = ["llamada", "#"] + [n for _, n in COLUMNAS]
    print("  ".join(f"{c:>10}" for c in cab))
    for ll in llamadas:
        for i, t in enumerate(_turnos(ll), 1):
            tt = t.get("tiempos_s", {})
            fila = [ll["_ruta"][:10], str(i)] + [_fmt(tt[k], k) if k in tt else "-" for k, _ in COLUMNAS]
            print("  ".join(f"{c:>10}" for c in fila))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")   # consola de Windows (cp1252)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default=config.LLAMADAS_DIR)
    ap.add_argument("--ultimas", type=int, default=None)
    ap.add_argument("--por", choices=["grupo", "turno"], default="grupo")
    a = ap.parse_args()
    carpeta = a.dir if os.path.isabs(a.dir) else os.path.join(os.path.dirname(os.path.abspath(__file__)), a.dir)
    lls = _cargar(carpeta, a.ultimas)
    if not lls:
        print(f"No hay llamadas en {carpeta}")
    elif a.por == "turno":
        informe_por_turno(lls)
    else:
        informe_agregado(lls)
