#!/usr/bin/env bash
# Serve a local VLM behind an OpenAI-compatible API for tools/vlm_segment.py.
# Video frames never leave this host.
#
#   tools/serve_vlm.sh                               # Qwen3-VL-32B, FP8 weights, TP=2 on 2x A100 40GB
#   QUANT= GPUS=0,1 tools/serve_vlm.sh               # bf16: needs 2x 80GB (on 40GB cards it leaves <1GB KV)
#   MODEL=Qwen/Qwen3-VL-8B-Instruct QUANT= GPUS=0 tools/serve_vlm.sh
# On the DGX Station, TP=4 over GPUs 0,1,2,4 hung in the gloo handshake; stay on 0,1.
set -euo pipefail

MODEL="${MODEL:-Qwen/Qwen3-VL-32B-Instruct}"
GPUS="${GPUS:-0,1}"
QUANT="${QUANT-fp8}"
PORT="${PORT:-8100}"
TP="$(awk -F, '{print NF}' <<<"$GPUS")"

export CUDA_VISIBLE_DEVICES="$GPUS"
exec vllm serve "$MODEL" \
  --served-model-name step-vlm \
  --host 127.0.0.1 --port "$PORT" \
  --tensor-parallel-size "$TP" \
  --max-model-len "${MAX_LEN:-32768}" \
  --limit-mm-per-prompt '{"image": 256}' \
  --gpu-memory-utilization "${MEM_UTIL:-0.88}" \
  ${QUANT:+--quantization "$QUANT"}
