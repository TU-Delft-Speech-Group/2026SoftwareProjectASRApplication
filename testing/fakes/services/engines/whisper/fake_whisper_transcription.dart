import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:asr_application/services/engines/whisper/whisper_asr_pipeline.dart';
import 'package:asr_application/services/engines/whisper/whisper_mel_service.dart';
import 'package:asr_application/services/engines/whisper/whisper_tokenizer.dart';
import 'package:asr_application/services/shared/onnx/onnx_inference_contracts.dart';

const testSampleRate = 16000;

// Word -> token id. 'Ġ' is the byte-level BPE marker for a leading space.
const testWhisperWords = ['hello', 'there', 'friend', 'where', 'next', 'part'];
int testWhisperTokenId(String w) => testWhisperWords.indexOf(w);

class _NoBackend implements OnnxInferenceBackendContract {
  @override
  dynamic noSuchMethod(Invocation invocation) => throw UnimplementedError();
}

/// Returns one scripted sentence per decode and never touches ONNX.
class ScriptedWhisperPipeline extends WhisperAsrPipeline {
  ScriptedWhisperPipeline(this.script)
    : super(encoderPath: 'e', decoderPath: 'd', backend: _NoBackend());

  final List<String> script;
  int calls = 0;

  @override
  Future<List<int>> greedyDecode({
    required Float32List melFeatures,
    required List<int> forcedTokens,
    int maxTokens = 224,
    int eosToken = 50257,
  }) async {
    final text = script[calls++];
    return [for (final w in text.split(' ')) testWhisperTokenId(w), eosToken];
  }
}

/// Records how many samples each decode received.
class RecordingWhisperMelService extends WhisperMelService {
  final lengths = <int>[];

  @override
  Float32List compute(Float64List audio) {
    lengths.add(audio.length);
    return Float32List(1);
  }
}

/// Tokenizer with only [testWhisperWords] in its vocabulary.
Future<WhisperTokenizer> buildTestWhisperTokenizer() async {
  final dir = await Directory.systemTemp.createTemp('wtok');
  final f = File('${dir.path}/tokenizer.json');
  await f.writeAsString(
    jsonEncode({
      'model': {
        'vocab': {for (final w in testWhisperWords) '\u0120$w': testWhisperTokenId(w)},
      },
    }),
  );
  return WhisperTokenizer.load(f.path);
}

/// [seconds] of loud audio, optionally with a silent 100 ms stretch at [quietAt].
Float32List testAudio(double seconds, {double? quietAt}) {
  final n = (seconds * testSampleRate).round();
  final a = Float32List(n);
  for (int i = 0; i < n; i++) {
    final t = i / testSampleRate;
    final quiet = quietAt != null && t >= quietAt && t < quietAt + 0.1;
    a[i] = quiet ? 0.0 : (i.isEven ? 0.5 : -0.5);
  }
  return a;
}
