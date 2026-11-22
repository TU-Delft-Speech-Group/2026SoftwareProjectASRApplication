import 'dart:typed_data';

import 'package:asr_application/services/shared/onnx/onnx.dart';
import 'package:flutter_onnxruntime/flutter_onnxruntime.dart'
    show OrtSessionOptions;

/// Numeric tensor for Whisper pipeline tests; remembers whether it was disposed.
class FakeWhisperTensor implements OnnxTensorContract {
  FakeWhisperTensor(this.shape, [List<num>? values]) : values = values ?? const [];

  @override
  final List<int> shape;
  final List<num> values;
  bool disposed = false;

  @override
  Future<Float32List> asFloat32List() async =>
      Float32List.fromList(values.map((v) => v.toDouble()).toList());

  @override
  Future<List<dynamic>> asList() async => values;

  @override
  Future<void> dispose() async {
    disposed = true;
  }
}

typedef FakeWhisperRun = Map<String, OnnxTensorContract> Function(
  Map<String, OnnxTensorContract> inputs,
);

/// Session that answers each run with [onRun] and counts the runs.
class FakeWhisperSession implements OnnxInferenceSessionContract {
  FakeWhisperSession(this.onRun);

  final FakeWhisperRun onRun;
  int runs = 0;
  bool closed = false;

  @override
  Future<Map<String, OnnxTensorContract>> run(
    Map<String, OnnxTensorContract> inputs,
  ) async {
    runs++;
    return onRun(inputs);
  }

  @override
  Future<void> close() async {
    closed = true;
  }
}

/// Backend for the Whisper KV pipeline: sessions by file name ('enc', 'xkv',
/// 'dec'), counts created tensors, and with [fused] also offers the one-call
/// decoder step of the patched Android plugin (WhisperDecoderStepContract).
class FakeWhisperKvBackend
    implements OnnxInferenceBackendContract, WhisperDecoderStepContract {
  FakeWhisperKvBackend({required FakeWhisperRun decoderStep, this.fused = false})
    : dec = FakeWhisperSession(decoderStep);

  final bool fused;
  int createTensorCalls = 0;
  int fusedCalls = 0;

  final FakeWhisperSession dec;
  final FakeWhisperSession enc = FakeWhisperSession(
    (_) => {'last_hidden_state': FakeWhisperTensor([1, 1500, 8])},
  );
  final FakeWhisperSession xkv = FakeWhisperSession(
    (_) => {
      'cross_k': FakeWhisperTensor([2, 1, 2, 1500, 4]),
      'cross_v': FakeWhisperTensor([2, 1, 2, 1500, 4]),
    },
  );

  @override
  Future<OnnxInferenceSessionContract> createSessionFromAsset(
    String assetPath, {
    OrtSessionOptions? options,
  }) => createSessionFromFile(assetPath, options: options);

  @override
  Future<OnnxInferenceSessionContract> createSessionFromFile(
    String filePath, {
    OrtSessionOptions? options,
  }) async => switch (filePath) {
    'enc' => enc,
    'dec' => dec,
    'xkv' => xkv,
    _ => throw ArgumentError(filePath),
  };

  @override
  Future<OnnxTensorContract> createTensor(dynamic data, List<int> shape) async {
    createTensorCalls++;
    return FakeWhisperTensor(shape, (data as List).cast<num>());
  }

  @override
  Future<WhisperStepResult?> whisperDecoderStep({
    required OnnxInferenceSessionContract session,
    required int token,
    required int pos,
    required OnnxTensorContract selfK,
    required OnnxTensorContract selfV,
    required OnnxTensorContract crossK,
    required OnnxTensorContract crossV,
    required bool wantLogits,
  }) async {
    if (!fused) return null; // like a platform without the fused method
    fusedCalls++;
    final out = await session.run({
      'token': FakeWhisperTensor([1, 1], [token]),
      'pos': FakeWhisperTensor([1], [pos]),
      'self_k': selfK,
      'self_v': selfV,
      'cross_k': crossK,
      'cross_v': crossV,
    });
    final logits = wantLogits ? await out['logits']!.asFloat32List() : null;
    await selfK.dispose();
    await selfV.dispose();
    return WhisperStepResult(
      logits: logits,
      selfK: out['new_self_k']!,
      selfV: out['new_self_v']!,
    );
  }
}
