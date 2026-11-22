import 'dart:typed_data';

import 'package:flutter_test/flutter_test.dart';

import 'package:asr_application/services/engines/whisper/whisper_asr_pipeline.dart';
import 'package:asr_application/services/shared/onnx/onnx.dart';

import '../../../../testing/fakes/services/engines/whisper/fake_whisper_onnx.dart';

const _eos = 7;

// Deterministic fake decoder step: the best token depends on token and pos,
// EOS from position 12; the cache grows by one per step.
Map<String, OnnxTensorContract> _decoderStep(Map<String, OnnxTensorContract> i) {
  final token = (i['token']! as FakeWhisperTensor).values.first.toInt();
  final pos = (i['pos']! as FakeWhisperTensor).values.first.toInt();
  final s = i['self_k']!.shape;
  final best = pos >= 12 ? _eos : (token * 3 + pos) % _eos;
  final logits = List<num>.generate(10, (v) => v == best ? 1.0 : 0.0);
  final next = [s[0], s[1], s[2], s[3] + 1, s[4]];
  return {
    'logits': FakeWhisperTensor([1, 10], logits),
    'new_self_k': FakeWhisperTensor(next),
    'new_self_v': FakeWhisperTensor(next),
  };
}

Future<List<int>> _decode(FakeWhisperKvBackend b) async {
  final p = WhisperKvAsrPipeline(
    encoderPath: 'enc',
    decoderStepPath: 'dec',
    crossKvPath: 'xkv',
    backend: b,
  );
  await p.initialize();
  return p.greedyDecode(
    melFeatures: Float32List(80 * 3000),
    forcedTokens: const [1, 2],
    maxTokens: 30,
    eosToken: _eos,
  );
}

void main() {
  test('fused decoder step gives exactly the same tokens as the generic path', () async {
    final generic = FakeWhisperKvBackend(decoderStep: _decoderStep);
    final fused = FakeWhisperKvBackend(decoderStep: _decoderStep, fused: true);
    final a = await _decode(generic);
    final b = await _decode(fused);
    expect(b, a);
    expect(a.last, _eos);
    expect(fused.fusedCalls, generic.dec.runs); // one call per decoder step
    expect(fused.createTensorCalls, lessThan(generic.createTensorCalls));
  });

  test('falls back to the generic path when the fused step is unavailable', () async {
    final generic = FakeWhisperKvBackend(decoderStep: _decoderStep);
    final tokens = await _decode(generic);
    expect(generic.fusedCalls, 0);
    expect(generic.dec.runs, greaterThan(0));
    expect(tokens.last, _eos);
  });
}
