# Servidores de modelos (Nemotron ASR y Chatterbox TTS)

Corren **fuera** del proyecto principal (que usa Python 3.13 en Windows) porque:
- **NeMo / Nemotron**: solo soportado en Linux → WSL2.
- **Chatterbox**: desarrollado y probado con Python 3.11 y PyTorch pinneado → entorno propio.

El agente los usa por HTTP (`stt_nemotron.py`, `tts_chatterbox.py`). Desde Windows, WSL2 expone `localhost`.
Dos entornos separados porque NeMo y Chatterbox fijan versiones distintas de PyTorch.

## Requisitos
- WSL2 con Ubuntu y GPU NVIDIA visible (`nvidia-smi` dentro de WSL). Driver de Windows reciente; no instales driver en WSL.
- ~12 GB de disco para los dos entornos y modelos. La RTX 4080 SUPER (16 GB) aguanta Whisper + Nemotron + Chatterbox a la vez;
  si te quedas sin VRAM, Whisper puede quedarse en CPU o no cargarse (con `--stt nemotron` ya no se carga).

## Nemotron 3.5 ASR Streaming
```bash
# dentro de WSL
sudo apt-get update && sudo apt-get install -y libsndfile1 ffmpeg python3.11 python3.11-venv   # si no hay 3.11: usa `uv`
python3.11 -m venv ~/venv-nemotron && source ~/venv-nemotron/bin/activate
pip install Cython packaging fastapi "uvicorn[standard]"
pip install "git+https://github.com/NVIDIA/NeMo.git@main#egg=nemo_toolkit[asr]"
python /mnt/c/Users/adria/Desktop/Proyectos/Agentes/agente_pizzeria_local/servers/nemotron_server.py --chunk 3
```
`--chunk`: 0=80 ms, 1=160 ms, 3=320 ms (por defecto), 6=560 ms, 13=1,12 s. Más lookahead, más precisión y algo más de latencia.
Comprobar: `curl http://localhost:8201/salud`.

## Chatterbox Multilingual
```bash
python3.11 -m venv ~/venv-chatterbox && source ~/venv-chatterbox/bin/activate
pip install chatterbox-tts fastapi "uvicorn[standard]"
# Voz a clonar: WAV mono de 10-20 s, un solo hablante, sin ruido ni música (cópialo a WSL o usa /mnt/c/...)
python /mnt/c/Users/adria/Desktop/Proyectos/Agentes/agente_pizzeria_local/servers/chatterbox_server.py --voz ~/mi_voz.wav
```
Comprobar: `curl http://localhost:8202/salud`.

Clonar la voz de otra persona requiere su consentimiento; en España además conviene avisar de que la voz es sintética.

## Uso desde el agente (Windows)
```powershell
py server_voip.py --perfil experimental --llm-modelo <nombre de py llm.py --listar>
py server_voip.py --perfil experimental --tts piper        # experimental pero con Piper (para aislar Chatterbox)
py server_voip.py --stt nemotron                           # solo cambia el STT, el resto como en .env
py main_local.py --perfil experimental                     # prueba con micro y altavoces, sin teléfono
py metricas.py                                             # informe de tiempos agrupado por combinación
```
Si un servidor no responde al arrancar, el agente avisa y vuelve a Whisper / Edge-TTS.

## TTS en streaming (qwen3, qwen3l, cosyvoice3, cosyvoice2, xtts, pocket, chatterbox)
Un entorno por motor en WSL (`~/venv-qwen3`, `~/venv-cosyvoice`, `~/venv-xtts`, `~/venv-pocket`, `~/venv-chatterbox`),
todos servidos por `servers/tts_server.py` con el mismo protocolo (`POST /tts/stream` → PCM int16 en chunked).
```powershell
bash servers/instalar_wsl.sh            # desde WSL: crea los entornos (qwen3 cosyvoice xtts pocket)
bash servers/reparar_wsl.sh xtts cosyvoice   # arreglos de dependencias que hicieron falta (ver el script)
py main_local.py --tts pocket           # el servidor del motor se arranca solo y se apaga al salir (TTS_AUTOARRANQUE)
py bench_tts.py --tts piper kokoro pocket xtts qwen3   # tabla de 1er audio / rtf y WAV en muestras_tts/stream_*.wav
```
Logs de cada servidor: `tts_server_<motor>.log`. Las voces clonan `mi_voz.wav` (TTS_REF_WAV). Pocket TTS solo clona si aceptas
los términos en huggingface.co/kyutai/pocket-tts y haces `hf auth login` en WSL; si no, usa la voz `lola` del catálogo.
Licencias: XTTS-v2 = CPML (solo no comercial); Qwen3-TTS = Apache 2.0; CosyVoice = Apache 2.0.

### Con aceleración vLLM (la que da latencias de ~90 ms)
```
bash servers/instalar_vllm_wsl.sh        # venv-vllm-omni (Qwen3-TTS) y venv-cosyvoice-vllm
bash servers/reparar_wsl.sh cosyvoice-vllm
py main_local.py --tts qwen3v            # Qwen3-TTS 1.7B-Base en vLLM-Omni, voz clonada de mi_voz.wav
py main_local.py --tts qwen3vs           # 0.6B-Base, algo más rápido
py main_local.py --tts cosyvoice3v       # CosyVoice3 con LLM en vLLM (sigue en ~1,4 s hasta el primer audio)
```
Notas: vLLM-Omni se lanza con `VLLM_USE_FLASHINFER_SAMPLER=0` (FlashInfer compila con nvcc, que no hay en WSL) y
`--gpu-memory-utilization 0.36` (con 0.3 no cabe el KV cache en la 4080 con el escritorio usando ~2 GB). Cada etapa de vLLM
reserva su parte de VRAM: usa un solo motor a la vez. Más flags de vLLM con `TTS_ARGS_QWEN3V` en el `.env`.
`servers/instalar_trt_wsl.sh` instala TensorRT para `--trt` en CosyVoice (no mejoró la latencia).
