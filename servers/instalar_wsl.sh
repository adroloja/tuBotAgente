#!/usr/bin/env bash
# Instala un entorno por motor TTS en WSL (cada uno fija versiones distintas de torch/transformers).
# Uso (desde WSL):  bash instalar_wsl.sh [qwen3] [cosyvoice] [xtts] [pocket]     (sin argumentos: todos)
# Cada paso es independiente: si uno falla, los demás siguen. Registro en ~/tts_install.log
set -u
export PATH="$HOME/.local/bin:$PATH"
LOG=~/tts_install.log
SERV=${SERV:-/mnt/c/Users/adria/Desktop/Proyectos/Agentes/agente_pizzeria_local/servers}
PEDIDOS=("$@"); [ ${#PEDIDOS[@]} -eq 0 ] && PEDIDOS=(qwen3 cosyvoice xtts pocket)
COMUN="fastapi uvicorn[standard] numpy"

paso() { echo "=== $(date +%T) $*" | tee -a "$LOG"; }

instalar_qwen3() {
  uv venv -p 3.12 ~/venv-qwen3 && source ~/venv-qwen3/bin/activate
  uv pip install qwen-tts $COMUN soundfile
}

instalar_cosyvoice() {
  # CosyVoice recomienda Python 3.10 y conda; con uv se evita deepspeed/tensorrt (no hacen falta para inferencia en PyTorch)
  [ -d ~/CosyVoice ] || git clone --depth 1 --recursive https://github.com/FunAudioLLM/CosyVoice.git ~/CosyVoice
  uv venv -p 3.10 ~/venv-cosyvoice && source ~/venv-cosyvoice/bin/activate
  grep -v -i -E "^(deepspeed|tensorrt|onnxruntime-gpu|openai-whisper)" ~/CosyVoice/requirements.txt > /tmp/req_cosy.txt
  uv pip install -r /tmp/req_cosy.txt --extra-index-url https://download.pytorch.org/whl/cu121 --index-strategy unsafe-best-match
  uv pip install onnxruntime-gpu $COMUN huggingface_hub
}

instalar_xtts() {
  uv venv -p 3.11 ~/venv-xtts && source ~/venv-xtts/bin/activate
  uv pip install coqui-tts $COMUN
}

instalar_pocket() {
  uv venv -p 3.12 ~/venv-pocket && source ~/venv-pocket/bin/activate
  uv pip install pocket-tts $COMUN
}

for p in "${PEDIDOS[@]}"; do
  paso "inicio $p"
  ( set -e; "instalar_$p" ) >>"$LOG" 2>&1 && paso "OK $p" || paso "FALLO $p (ver $LOG)"
done
paso "terminado"
