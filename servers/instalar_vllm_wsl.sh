#!/usr/bin/env bash
# Aceleración con vLLM (la que hace falta para latencias de ~150 ms):
#   venv-vllm-omni   vLLM-Omni sirviendo Qwen3-TTS (streaming nativo, endpoint /v1/audio/speech)
#   venv-cosyvoice-vllm  CosyVoice2/3 con load_vllm=True (vLLM 0.11 + transformers 4.57)
# Uso (desde WSL):  bash instalar_vllm_wsl.sh [omni] [cosyvoice]     Registro: ~/tts_install.log
export PATH="$HOME/.local/bin:$PATH"
LOG=~/tts_install.log
PEDIDOS=("$@"); [ ${#PEDIDOS[@]} -eq 0 ] && PEDIDOS=(omni cosyvoice)

ok() { [ $? -eq 0 ] || { echo "=== $(date +%T) FALLO: $1" | tee -a "$LOG"; return 1; }; }

instalar_omni() {
  uv venv -p 3.12 ~/venv-vllm-omni >> $LOG 2>&1 && source ~/venv-vllm-omni/bin/activate || return 1
  uv pip install vllm --torch-backend=auto >> $LOG 2>&1; ok "vllm" || return 1
  uv pip install "git+https://github.com/vllm-project/vllm-omni.git" >> $LOG 2>&1; ok "vllm-omni" || return 1
  python -c "import vllm, vllm_omni; print('vllm', vllm.__version__)" >> $LOG 2>&1; ok "import vllm_omni"
}

instalar_cosyvoice() {
  uv venv -p 3.10 ~/venv-cosyvoice-vllm >> $LOG 2>&1 && source ~/venv-cosyvoice-vllm/bin/activate || return 1
  uv pip install "vllm==0.11.0" "transformers==4.57.1" "numpy==1.26.4" >> $LOG 2>&1; ok "vllm 0.11" || return 1
  uv pip install conformer diffusers hydra-core HyperPyYAML inflect librosa lightning modelscope omegaconf onnx \
      onnxruntime-gpu pyarrow pyworld rich soundfile x-transformers wetext wget openai-whisper "setuptools<81" \
      huggingface_hub fastapi "uvicorn[standard]" "numpy==1.26.4" >> $LOG 2>&1; ok "deps cosyvoice" || return 1
  python -c "import vllm, torch; print('vllm', vllm.__version__, 'torch', torch.__version__, torch.cuda.is_available())" >> $LOG 2>&1
}

for p in "${PEDIDOS[@]}"; do
  echo "=== $(date +%T) inicio vllm-$p" >> $LOG
  "instalar_$p" && echo "=== $(date +%T) OK vllm-$p" >> $LOG || echo "=== $(date +%T) FALLO vllm-$p" >> $LOG
  deactivate 2>/dev/null
done
echo "=== $(date +%T) vllm terminado" >> $LOG
