#!/usr/bin/env bash
# SpeechBrain Whisper checkpoint -> .asrmodel for the DISC app, in one command.
#
#   ./convert_sb.sh <whisper.ckpt> <base> <name> <lang>
#   ./convert_sb.sh save/CKPT+.../whisper.ckpt openai/whisper-small WhisperSmallNlKvQ8 nl
#
# Steps (all outputs in build/<name>/):
#   1. sb_to_hf.py           checkpoint -> Hugging Face format          hf/
#   2. export_whisper_onnx.py HF -> ONNX encoder + full decoder (FP32)   onnx/
#   3. quantize_int8.py      INT8 encoder + decoder                      onnx/*_int8.onnx
#   4. export_kv_decoder.py  KV-cache decoder: cross_kv + decoder_step   onnx-kv/
#   5. fix_logits_int8.py    fast INT8 output layer for decoder_step     onnx-kv/
#   6. package_whisper.py    KV .asrmodel (INT8 encoder + KV decoder)    <name>.asrmodel
# Large-v3 / turbo (128 mel bins) are packaged with package_turbo.py instead of step 6.
set -euo pipefail
cd "$(dirname "$0")"
CKPT=${1:?checkpoint}; BASE=${2:?base model, e.g. openai/whisper-small}; NAME=${3:?model name}; LANG=${4:?language, e.g. nl}
OUT=build/$NAME
mkdir -p "$OUT"

python3 sb_to_hf.py --ckpt "$CKPT" --base "$BASE" --out "$OUT/hf"
python3 export_whisper_onnx.py --hf "$OUT/hf" --out "$OUT/onnx"
python3 quantize_int8.py --dir "$OUT/onnx"
python3 export_kv_decoder.py --hf "$OUT/hf" --out "$OUT/onnx-kv" --lang "$LANG"
python3 fix_logits_int8.py "$OUT/onnx-kv/decoder_step_int8.onnx"
python3 package_whisper.py kv \
  --encoder "$OUT/onnx/encoder_model_int8.onnx" \
  --cross-kv "$OUT/onnx-kv/cross_kv_int8.onnx" \
  --decoder-step "$OUT/onnx-kv/decoder_step_int8.onnx" \
  --tokenizer "$OUT/hf/tokenizer.json" \
  --name "$NAME" --lang "$LANG" --out-dir "$OUT"
echo "Done: $OUT/$NAME.asrmodel"
