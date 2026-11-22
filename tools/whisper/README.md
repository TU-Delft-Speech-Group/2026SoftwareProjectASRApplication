# Whisper tools for the DISC app

Scripts to turn a fine-tuned SpeechBrain Whisper checkpoint into an `.asrmodel`
package for the app, and to evaluate it. Models, data and results are not in
git (see `.gitignore`); the speech data is confidential.

## Setup

```bash
python3 -m venv venv && source venv/bin/activate
pip install torch transformers onnx onnxruntime numpy librosa soundfile jiwer
```

## Conversion: checkpoint to app package

One command:

```bash
./convert_sb.sh <path>/save/CKPT+.../whisper.ckpt openai/whisper-small WhisperSmallNlKvQ8 nl
```

| Step | Script | Output (in `build/<name>/`) |
|---|---|---|
| 1 | `sb_to_hf.py` | `hf/`: Hugging Face model (weights from the checkpoint, tokenizer from the base model) |
| 2 | `export_whisper_onnx.py` | `onnx/encoder_model.onnx`, `onnx/decoder_model.onnx` (FP32, opset 14) |
| 3 | `quantize_int8.py` | `onnx/*_int8.onnx` (dynamic INT8, MatMul + Gather, weights only) |
| 4 | `export_kv_decoder.py` | `onnx-kv/cross_kv*.onnx`, `onnx-kv/decoder_step*.onnx` |
| 5 | `fix_logits_int8.py` | faster INT8 output layer in `decoder_step_int8.onnx` |
| 6 | `package_whisper.py kv` | `<name>.asrmodel` (app picks the KV pipeline because `cross_kv.onnx` is present) |

- `--base` must match the size the checkpoint was trained from (`openai/whisper-small`, `openai/whisper-base`, ...). `sb_to_hf.py` refuses to save if a weight is missing or has the wrong shape.
- Large-v3 / turbo use 128 mel bins and shifted token ids; package them with `package_turbo.py`.
- **The app uses the KV package.** The full decoder from step 2 is only needed for a package without KV cache. With current transformers versions its traced sequence length can become fixed (the export prints a warning); the September models were exported with an older version.
- A package without KV cache: `package_whisper.py full --dir build/<name>/onnx --name <name> --lang nl` (uses the FP32 files; rename the `_int8` files to package INT8).

## Verification of the pipeline

| Check | Command | Result (Nov 2026) |
|---|---|---|
| Step 1 reproduces the earlier conversion | `sb_to_hf.py ... --compare whisper-small-en-hf` | IDENTICAL: 479 tensors, max diff 0 |
| Steps 2–3: encoder reproduces `whisper-small-en-onnx-v2` | run both encoders on the same input | FP32 and INT8: max diff 0 |
| Steps 4–5 KV decoder | built-in checks of `export_kv_decoder.py` / `fix_logits_int8.py` | step vs HF decoder 4.0e-05; argmax 10/10; fixed step 67.1 → 19.3 ms |
| KV package reproduces the app model | greedy decoding, same input | same 30 tokens |
| End to end | `eval_m01.py` on the rebuilt package (English DysOne, 458 utts) | WER 26.2%, S/D/I 713/55/89, CER 15.3%: identical to the original |

## Evaluation

| Script | What it measures |
|---|---|
| `eval_m01.py` | Offline WER / CER / RTF on DysOne (booth) and Spon0513 (home), English and Dutch; optional prompt and VAD |
| `stream_sim.py` | Streaming WER and caption delay with the app's exact logic and the phone's timing (`--selftest` checks the logic without models) |
| `stream_test_v2.py` | Streaming vs non-streaming on LibriSpeech (fixed samples, reproducible) |
| `compare_sb_vs_onnx.py` | Per-utterance comparison with SpeechBrain result files |
| `bench_kv.py` | KV-cache vs full decoder: speed and identical output |
| `mem_test.py`, `speed_test.py`, `mixed_test.py` | ONNX Runtime memory settings: peak memory, speed, same output |

Superseded by `stream_test_v2.py` and `eval_m01.py`, kept for reference:
`eval_librispeech.py`, `eval_improved.py`, `test_streaming_vs_nonstreaming.py`.

Per-utterance hypotheses are written next to the data (`<data>/results/`), never to this folder.
