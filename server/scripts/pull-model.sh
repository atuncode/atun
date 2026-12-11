#!/bin/sh
# Downloads the model from Hugging Face into Ollama, then derives the variant atun talks to: same weights plus the renderer/parser Ollama needs
# to turn Qwen3.8's tool calls into structured calls (a plain GGUF from Hugging Face has none of that), and Qwen's recommended sampling.
# Runs by itself on every `docker compose up` (service model-init): downloads on the first run, skips when the model is already there (FORCE=1 re-downloads).
set -eu
: "${ATUN_HF_MODEL:?set ATUN_HF_MODEL, e.g. hf.co/huihui-ai/Huihui-Qwen3.8-27B-abliterated-GGUF:Q6_K}" "${ATUN_MODEL:?set ATUN_MODEL}"
RENDERER="${ATUN_RENDERER:-qwen3.8}"
PARSER="${ATUN_PARSER:-qwen3.5}"

ollama serve >/tmp/ollama-serve.log 2>&1 &
for _ in $(seq 1 60); do ollama list >/dev/null 2>&1 && break; sleep 1; done
ollama list >/dev/null 2>&1 || { echo "ollama did not start:"; cat /tmp/ollama-serve.log; exit 1; }

if [ -z "${FORCE:-}" ] && ollama list 2>/dev/null | awk 'NR>1 {print $1}' | grep -qx "${ATUN_MODEL}:latest\|${ATUN_MODEL}"; then
  echo "model ${ATUN_MODEL} is already there: nothing to download"; exit 0
fi
echo "pulling ${ATUN_HF_MODEL} ..."
ollama pull "${ATUN_HF_MODEL}"

if [ "${ATUN_MODEL}" = "${ATUN_HF_MODEL}" ]; then
  echo "ATUN_MODEL is the Hugging Face name itself: no derived model created (tool calls may not parse)"; exit 0
fi
cat > /tmp/Modelfile <<MODELFILE
FROM ${ATUN_HF_MODEL}
RENDERER ${RENDERER}
PARSER ${PARSER}
PARAMETER temperature 1
PARAMETER top_k 20
PARAMETER top_p 0.95
PARAMETER min_p 0
PARAMETER presence_penalty 0
PARAMETER repeat_penalty 1
MODELFILE
ollama create "${ATUN_MODEL}" -f /tmp/Modelfile
echo "ready: ${ATUN_MODEL} (weights from ${ATUN_HF_MODEL})"
