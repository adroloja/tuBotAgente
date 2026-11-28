#!/usr/bin/env bash
# TensorRT para el flow de CosyVoice (flag --trt). El motor .plan se construye la primera vez que arranca (varios minutos).
export PATH="$HOME/.local/bin:$PATH"
source ~/venv-cosyvoice-vllm/bin/activate
uv pip install "tensorrt-cu12==10.13.2.6" 2>&1 | tail -n 3
python -c "import tensorrt; print('tensorrt', tensorrt.__version__)" 2>&1 | tail -n 1
