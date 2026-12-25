import 'dart:typed_data';

import 'package:asr_application/services/engines/espnet/decoder/joint_ctc_transformer_beam_search.dart';
import 'package:asr_application/services/engines/espnet/decoder/transformer_decoder_runner.dart';
import 'package:flutter_test/flutter_test.dart';

const _vocab = 5;
const _time = 8;

class _PlainRunner implements TransformerDecoderRunner {
  _PlainRunner({this.failAt});
  final int? failAt;
  final List<Object> created = [];
  final Map<Object, int> disposed = {};
  int steps = 0;

  @override
  int get vocab => _vocab;
  @override
  int get numLayers => 2;

  List<Object> _newCaches() {
    final caches = [Object(), Object()];
    created.addAll(caches);
    return caches;
  }

  @override
  Future<List<Object>> initialCaches() async => _newCaches();

  @override
  Future<TransformerDecoderStep> step({
    required List<int> prefix,
    required List<Object> caches,
  }) async {
    expect(caches.any(disposed.containsKey), isFalse, reason: 'freed too early');
    if (++steps == failAt) throw StateError('decoder failed');
    final logProbs = Float64List.fromList([
      for (int i = 0; i < _vocab; i++)
        -((prefix.length * 7 + prefix.last * 3 + i * 5) % 11) / 3,
    ]);
    return TransformerDecoderStep(logProbs: logProbs, caches: _newCaches());
  }

  @override
  Future<void> dispose() async {}
}

class _Runner extends _PlainRunner implements DisposableDecoderCaches {
  _Runner({super.failAt});

  @override
  Future<void> disposeCaches(Iterable<Object> caches) async {
    for (final c in caches) {
      disposed[c] = (disposed[c] ?? 0) + 1;
    }
  }
}

Future<List<int>> _decode(TransformerDecoderRunner runner, int beam) =>
    JointCtcTransformerBeamSearch(
      decoder: runner,
      ctcLogits: [
        for (int i = 0; i < _time * _vocab; i++) ((i * 7) % 13) / 3,
      ],
      ctcShape: const [1, _time, _vocab],
      blankId: 0,
      sosId: 4,
      eosId: 4,
      beamSize: beam,
    ).decode();

void _expectAllFreedOnce(_Runner r) {
  expect(r.disposed.length, r.created.length);
  expect(r.disposed.values.every((n) => n == 1), isTrue);
}

void main() {
  for (final beam in [1, 3]) {
    test('beam $beam: frees every cache once, same tokens', () async {
      final runner = _Runner();
      final tokens = await _decode(runner, beam);
      expect(runner.steps, greaterThan(1));
      _expectAllFreedOnce(runner);
      expect(tokens, await _decode(_PlainRunner(), beam));
    });
  }

  test('frees every cache when the decoder fails', () async {
    final runner = _Runner(failAt: 2);
    await expectLater(_decode(runner, 3), throwsStateError);
    _expectAllFreedOnce(runner);
  });
}
