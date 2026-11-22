import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';

import 'runtime_loader.dart';

void main() {
  late Directory dir;
  setUp(() async => dir = await Directory.systemTemp.createTemp('bench_engine'));
  tearDown(() async => dir.delete(recursive: true));

  test('a Whisper package is loaded with the Whisper engine', () async {
    await File('${dir.path}/manifest.json').writeAsString(jsonEncode({
      'format_version': '3',
      'engine': 'whisper',
      'model_name': 'WhisperTest',
      'vocab': {'language': 'nl', 'task': 'transcribe'},
      'files': {},
    }));
    expect(await BenchmarkRuntime.engineForDir(dir.path), 'whisper');
  });

  test('a folder without manifest keeps the ESPnet path (old packages)', () async {
    expect(await BenchmarkRuntime.engineForDir(dir.path), 'espnet');
  });
}
