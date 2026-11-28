#!/usr/bin/env bash
# Arreglos tras instalar_wsl.sh / instalar_vllm_wsl.sh. Uso: bash reparar_wsl.sh xtts cosyvoice cosyvoice-vllm
export PATH="$HOME/.local/bin:$PATH"
LOG=~/tts_install.log
for p in "$@"; do
  echo "=== $(date +%T) reparar $p" >> $LOG
  case $p in
    xtts)  # coqui-tts no instala torch, su código usa API de transformers 4.x, y torchaudio >= 2.9 exige torchcodec (falla en WSL)
      source ~/venv-xtts/bin/activate
      uv pip uninstall torchcodec >> $LOG 2>&1
      uv pip install "torch==2.8.*" "torchaudio==2.8.*" --index-url https://download.pytorch.org/whl/cu128 >> $LOG 2>&1
      uv pip install "transformers>=4.57,<5" >> $LOG 2>&1 ;;
    cosyvoice)  # el frontend importa whisper; hyperpyyaml/matcha usan pkg_resources (quitado de setuptools 81+)
      source ~/venv-cosyvoice/bin/activate
      uv pip install openai-whisper "setuptools<81" >> $LOG 2>&1 ;;
    cosyvoice-vllm)  # transformers 4.57 exige huggingface_hub < 1.0, y diffusers reciente no lo soporta: la versión de CosyVoice
      source ~/venv-cosyvoice-vllm/bin/activate
      uv pip install "huggingface_hub<1.0" "diffusers==0.29.0" gdown matplotlib networkx tensorboard >> $LOG 2>&1 ;;
  esac
  deactivate 2>/dev/null
done
echo "=== $(date +%T) reparado" >> $LOG
