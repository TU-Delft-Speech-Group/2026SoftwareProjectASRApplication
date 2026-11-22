# Whisper tests: what is and isn't tested

Same three layers as the rest of the app: `test/` (unit tests, run anywhere),
`testing/` (shared fakes), `integration_test/` (real models, needs a device).

## Unit tests (`flutter test`, no device, no real model)

| File | What it checks |
|---|---|
| `test/services/engines/whisper/whisper_kv_pipeline_test.dart` | KV-cache decoding: forced prefix then one token per step, cache grows by one per step, every tensor is released, stops at the token limit, all three sessions are closed |
| `test/services/engines/whisper/whisper_kv_fused_step_test.dart` | The one-call decoder step gives exactly the same tokens as the generic path, uses one call per step, and falls back when the platform has no fused step |
| `test/services/engines/whisper/whisper_mel_mismatch_test.dart` | A clear error when a model gets the wrong number of mel bins (80 vs 128) |
| `test/services/engines/whisper/whisper_transcription_service_test.dart` | Streaming logic: 1 s minimum and step, local agreement keeps confirmed words fixed, pause commit decodes only new audio, cap commit cuts at the quiet point and carries the rest over, absolute positions after the recorder drops old audio, flush at stop decodes the last words |
| `test/ui/home_page/recording_coordinator_test.dart` (flush group) | Stop waits for a running decode, then flushes the rest |
| `test/benchmark/runtime_loader_test.dart` | The benchmark loads Whisper packages through the engine named in `manifest.json`; packages without a manifest keep the ESPnet path |

Shared fakes: `testing/fakes/services/engines/whisper/` (fake ONNX tensors,
sessions and KV backend; scripted pipeline, mel recorder, tokenizer, test audio).

## Integration test (needs a device or `-d macos` with Xcode)

`integration_test/benchmark_test.dart` streams the bundled Spon0513 recordings
through the real recorder, coordinator and model, and checks the WER:

    RUN_BENCHMARK=1 ASRMODEL_PATH=/path/WhisperSmallNlKvQ8.asrmodel LANGUAGE=Dutch \
      flutter test integration_test/benchmark_test.dart -d macos

## Not covered by automated tests (checked another way)

| What | How it was checked |
|---|---|
| Real ONNX models and accuracy | `tools/whisper/eval_m01.py` and `stream_sim.py` (M01 and M02, offline and streaming) |
| Conversion pipeline | Rebuilt the English model: identical weights, encoder outputs and WER (`tools/whisper/README.md`) |
| Speed, memory, freezes on Android | App timing/memory log in Android bug reports (3 devices) |
| Patched ONNX plugin (background thread, fused step; Kotlin) | Phone tests: 0 ANRs, same tokens; the Dart side is unit-tested |
| Foreground service, screen on, mic permission | Manual phone tests |
| UI | Bachelor team's widget and screenshot tests |
