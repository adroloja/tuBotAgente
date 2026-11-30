import argparse
import asyncio
import json
import os
import threading
import time
from colorama import init as colorama_init, Fore, Style
from carta import cargar_carta, descripcion_item
from agent_local import AgenteLocal, es_despedida as _es_despedida
import stt
import tts_stream
from stt import escuchar, hotwords_de_carta
from tts import hablar
from pdf_pedido import generar_pdf_pedido, enviar_email_pedido
import arranque
import config
from registro_llamada import RegistroLlamada

colorama_init()

def _imprimir_resumen(datos: dict, nombre_restaurante: str):
    print(f"\n{Fore.GREEN}{'=' * 50}")
    print(f"  RESUMEN DEL PEDIDO — {nombre_restaurante}")
    print(f"{'=' * 50}{Style.RESET_ALL}")
    print(f"  Cliente:    {datos.get('nombre_cliente', '—')}")
    print(f"  Tipo:       {datos.get('tipo_pedido', '—')}")
    if datos.get("programado"):
        print(f"  PROGRAMADO: {datos['programado'].replace('T', ' ')}")
    if datos.get("tipo_pedido") == "domicilio":
        print(f"  Dirección:  {datos.get('direccion', '—')}")
        pago = (datos.get("forma_pago") or "—") + (f" (paga con {datos['paga_con']:.2f}€)" if datos.get("paga_con") else "")
        print(f"  Pago:       {pago}")
    print(f"  Artículos:")
    for it in datos.get("items", []):
        print(f"    - {it.get('cantidad', 1)}x {descripcion_item(it)} @ {it.get('precio_unitario', it.get('precio', ''))}")
    if datos.get("recargo_domicilio"):
        print(f"  Recargo domicilio: {datos['recargo_domicilio']:.2f}€")
    if datos.get("total") is not None:
        print(f"  TOTAL:      {datos['total']:.2f}€")
    if datos.get("notas"):
        print(f"  Notas:      {datos['notas']}")
    print(f"{Fore.GREEN}{'=' * 50}{Style.RESET_ALL}\n")


_LOG_METRICAS = os.path.join(os.path.dirname(os.path.abspath(__file__)), config.LLAMADAS_DIR, "local_metricas.jsonl")


async def _decir(frase: str, voz: str) -> float | None:
    """Habla una frase; devuelve el instante (perf_counter) en que empezó a sonar, si el motor lo mide."""
    tts_stream.ultimas_metricas.clear()
    await hablar(frase, voz)
    return tts_stream.ultimas_metricas.get("t_primer_audio_abs")


async def _responder(agente, texto_usuario: str, voz: str) -> tuple[str, dict]:
    """El modelo genera en un hilo y cada frase completa se habla según llega (no hay que esperar a la respuesta entera)."""
    loop = asyncio.get_running_loop()
    cola: asyncio.Queue = asyncio.Queue()

    def productor():
        try:
            for frase in agente.chat_stream(texto_usuario):
                loop.call_soon_threadsafe(cola.put_nowait, frase)
        except Exception as exc:
            loop.call_soon_threadsafe(cola.put_nowait, exc)
        finally:
            loop.call_soon_threadsafe(cola.put_nowait, None)

    t0 = time.perf_counter()
    tarea = asyncio.ensure_future(asyncio.to_thread(productor))
    frases, t = [], {}
    while True:
        item = await cola.get()
        if item is None:
            break
        if isinstance(item, Exception):
            await tarea
            raise item
        if "llm_1a_frase_s" not in t:
            t["llm_1a_frase_s"] = time.perf_counter() - t0
        frases.append(item)
        print(f"{Fore.BLUE}Agente:{Style.RESET_ALL} {item}")
        t_audio = await _decir(item, voz)
        if t_audio is not None and "t_primer_audio_abs" not in t:
            t["t_primer_audio_abs"] = t_audio
            t["tts_1er_audio_s"] = tts_stream.ultimas_metricas.get("ttfa_s")
    await tarea
    t["respuesta_completa_s"] = time.perf_counter() - t0
    t["t0"] = t0
    return " ".join(frases), t


def _imprimir_metricas(texto_cliente: str, respuesta: str, t: dict, agente):
    """Línea de tiempos del turno y registro en llamadas/local_metricas.jsonl (para comparar motores)."""
    ult = stt.ultimo
    m = getattr(agente, "metricas_turno", {}) or {}
    r = {"cliente": texto_cliente, "agente": respuesta, "tts": config.TTS_MOTOR, "stt_s": ult.get("stt_s"),
         "llm_ttft_s": m.get("llm_ttft_s"), "llm_1a_frase_s": t.get("llm_1a_frase_s"), "llm_tok_s": m.get("llm_tok_s"),
         "tts_1er_audio_s": t.get("tts_1er_audio_s"), "respuesta_completa_s": t.get("respuesta_completa_s")}
    if t.get("t_primer_audio_abs") and ult.get("t_fin"):
        r["latencia_s"] = t["t_primer_audio_abs"] - ult["t_fin"]                  # cliente calla -> empieza a sonar
        r["latencia_percibida_s"] = r["latencia_s"] + (ult.get("silencio_s") or 0.0)   # + silencio que hubo que esperar
    f = lambda v, d=2: "-" if v is None else f"{v:.{d}f}s"
    partes = [f"STT {f(r['stt_s'])}", f"LLM ttft {f(r['llm_ttft_s'])} · 1ª frase {f(r['llm_1a_frase_s'])}"
              + (f" · {r['llm_tok_s']:.0f} tok/s" if r["llm_tok_s"] else ""),
              f"TTS 1er audio {f(r['tts_1er_audio_s'], 3)}"]
    linea = " | ".join(partes)
    if "latencia_s" in r:
        linea += (f"\n  [tiempos] cliente calla -> empieza a sonar: {r['latencia_s']:.2f}s "
                  f"({r['latencia_percibida_s']:.2f}s contando el silencio de cierre) · respuesta completa {f(r['respuesta_completa_s'])}")
    print(f"{Fore.CYAN}  [tiempos] {linea}{Style.RESET_ALL}")
    try:
        os.makedirs(os.path.dirname(_LOG_METRICAS), exist_ok=True)
        with open(_LOG_METRICAS, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"t": time.strftime("%Y-%m-%d %H:%M:%S"), **r}, ensure_ascii=False) + "\n")
    except OSError:
        pass


async def main():
    parser = argparse.ArgumentParser(description="Agente pizzería modo local")
    parser.add_argument("--carta", default=None, help="Ruta al fichero JSON de carta")
    arranque.anadir_argumentos(parser)
    args = parser.parse_args()

    arranque.aplicar(args)
    print(f"{Fore.CYAN}Motores:\n{arranque.resumen()}{Style.RESET_ALL}")
    arranque.precalentar(lambda t: print(f"{Fore.CYAN}{t}{Style.RESET_ALL}"))
    arranque.mantener_caliente()

    ruta_carta = args.carta or config.CARTA_JSON
    print(f"{Fore.CYAN}Cargando carta: " + (f"SaaS {config.SAAS_URL}" + (f" · local {config.SAAS_LOCAL}" if config.SAAS_LOCAL else "") if config.SAAS_ACTIVO
                                          else ruta_carta) + Style.RESET_ALL)
    carta = arranque.abrir_carta(ruta_carta)
    print(f"  Restaurante: {carta.restaurante['nombre']}")
    print(f"  Agente:      {carta.agente['nombre']}")

    agente = AgenteLocal(carta)
    hotwords = ", ".join(hotwords_de_carta(carta))
    stt.fijar_contexto(carta)   # contexto de Qwen3-ASR (solo se usa con --stt qwen3asr)
    voz = carta.agente.get("voz_edge_tts", "es-ES-ElviraNeural")

    # Saludo inicial
    print(f"\n{Fore.YELLOW}Generando saludo inicial...{Style.RESET_ALL}")
    saludo = agente.saludo_inicial()
    print(f"{Fore.BLUE}Agente:{Style.RESET_ALL} {saludo}")
    t_saludo = await _decir(saludo, voz)
    if tts_stream.ultimas_metricas.get("ttfa_s") is not None:
        print(f"{Fore.CYAN}  [tiempos] saludo: TTS 1er audio {tts_stream.ultimas_metricas['ttfa_s']:.3f}s{Style.RESET_ALL}")

    registro = RegistroLlamada(destino="local (micrófono)")
    registro.turno("(inicio)", saludo, {}, [])
    resultado, datos = "error", None

    try:
        # Bucle principal
        while True:
            texto_usuario = escuchar(initial_prompt=hotwords)

            if texto_usuario is None:
                print(f"  {Fore.YELLOW}[no se detectó voz]{Style.RESET_ALL}")
                continue

            print(f"{Fore.GREEN}Cliente:{Style.RESET_ALL} {texto_usuario}")

            respuesta, tiempos = await _responder(agente, texto_usuario, voz)
            _imprimir_metricas(texto_usuario, respuesta, tiempos, agente)
            registro.turno(texto_usuario, respuesta,
                           {k: v for k, v in tiempos.items() if k.endswith("_s") and isinstance(v, (int, float))},
                           list(getattr(agente, "tools_turno", [])))

            # Fin fiable: el modelo ya registró el pedido. La despedida por texto es solo respaldo.
            if agente.pedido_confirmado or _es_despedida(respuesta):
                break

        # Extraer y procesar pedido
        print(f"\n{Fore.CYAN}Extrayendo pedido...{Style.RESET_ALL}")
        datos = agente.extraer_pedido()
        resultado = "pedido_confirmado" if datos else "sin_pedido"
    finally:
        # También con Ctrl+C o error: la conversación queda guardada (resultado "error")
        ruta = registro.guardar(resultado, datos)
        if ruta:
            print(f"{Fore.CYAN}Conversación guardada: {ruta}{Style.RESET_ALL}")

    if datos:
        _imprimir_resumen(datos, carta.restaurante["nombre"])
        ruta_pdf = generar_pdf_pedido(datos, carta.restaurante["nombre"])
        enviar_email_pedido(ruta_pdf, datos, carta.restaurante["nombre"])
    else:
        print(f"{Fore.RED}  No se pudo extraer el pedido.{Style.RESET_ALL}")


if __name__ == "__main__":
    asyncio.run(main())
