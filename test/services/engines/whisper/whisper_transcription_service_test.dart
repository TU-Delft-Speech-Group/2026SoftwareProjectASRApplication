import 'package:flutter_test/flutter_test.dart';

import 'package:asr_application/services/engines/whisper/whisper_tokenizer.dart';
import 'package:asr_application/services/engines/whisper/whisper_transcription_service.dart';
import 'package:asr_application/services/pipeline/asr_transcription_service.dart';

import '../../../../testing/fakes/services/engines/whisper/fake_whisper_transcription.dart';

void main() {
  late WhisperTokenizer tok;
  setUpAll(() async => tok = await buildTestWhisperTokenizer());

  WhisperTranscriptionService service(ScriptedWhisperPipeline p, RecordingWhisperMelService mel) =>
      WhisperTranscriptionService(
        pipeline: p,
        tokenizer: tok,
        language: 'nl',
        melService: mel,
      );

  test('waits for 1 s of audio, then decodes at most once per second', () async {
    final p = ScriptedWhisperPipeline(['hello', 'hello there']);
    final s = service(p, RecordingWhisperMelService());

    expect(await s.process([testAudio(0.5)]), isNull);
    expect(await s.process([testAudio(1.0)]), isA<OngoingResult>());
    expect(await s.process([testAudio(1.5)]), isNull); // < 1 s since last decode
    expect(await s.process([testAudio(2.0)]), isA<OngoingResult>());
    expect(p.calls, 2);
  });

  test('confirms words two decodes agree on, and keeps them fixed', () async {
    final p = ScriptedWhisperPipeline(['hello there', 'hello there friend', 'hello where next']);
    final s = service(p, RecordingWhisperMelService());

    final r1 = await s.process([testAudio(1)]);
    expect(r1!.confirmedText, '');

    final r2 = await s.process([testAudio(2)]);
    expect(r2!.confirmedText, 'hello there');
    expect(r2.hypothesis, 'hello there friend');

    // Later decode changes a confirmed word: confirmed text does not change,
    // and the display keeps it while following the new tail.
    final r3 = await s.process([testAudio(3)]);
    expect(r3!.confirmedText, 'hello there');
    expect(r3.hypothesis, 'hello there next');
    expect(r3.hypothesis.startsWith(r3.confirmedText), isTrue);
  });

  test('after a pause commit the next segment only decodes new audio', () async {
    final p = ScriptedWhisperPipeline(['hello', 'hello', 'next', 'next part']);
    final mel = RecordingWhisperMelService();
    final s = service(p, mel);

    await s.process([testAudio(1)]);
    await s.process([testAudio(2)]);
    expect(s.confirmedText, 'hello');

    // Coordinator: 5 s of silence, skipTo(live edge in frames), commit.
    s.skipTo((7 * testSampleRate) ~/ 160);
    s.commit();
    expect(s.confirmedText, '');

    await s.process([testAudio(8)]);
    expect(mel.lengths.last, 1 * testSampleRate); // only the second after the pause
  });

  test('cap commit cuts at the quiet point and carries the rest over', () async {
    final p = ScriptedWhisperPipeline([
      for (int i = 0; i < 9; i++) 'hello there',
      'hello there friend', // the cap decode
      'next',
    ]);
    final mel = RecordingWhisperMelService();
    final s = service(p, mel);

    for (int t = 1; t <= 9; t++) {
      expect(await s.process([testAudio(t.toDouble(), quietAt: 9.2)]), isA<OngoingResult>());
    }
    final cap = await s.process([testAudio(10.5, quietAt: 9.2)]);
    expect(cap, isA<SegmentResult>());
    expect(cap!.confirmedText, 'hello there friend');

    final cut = mel.lengths.last; // the cap decode covers [0, cut)
    expect(cut / testSampleRate, inInclusiveRange(9.2, 9.3)); // inside the silent 100 ms

    await s.process([testAudio(11.5, quietAt: 9.2)]);
    expect(mel.lengths.last, (11.5 * testSampleRate).round() - cut); // starts at the cut
  });

  test('uses absolute positions when the recorder has dropped old samples', () async {
    final p = ScriptedWhisperPipeline(['hello', 'there']);
    final mel = RecordingWhisperMelService();
    final s = service(p, mel);

    s.skipTo((40 * testSampleRate) ~/ 160); // segment starts at 40 s
    s.setRawAudioOffset(35 * testSampleRate); // buffer holds 35 s .. 42 s
    await s.process([testAudio(7)]);
    expect(mel.lengths.last, 2 * testSampleRate); // 40 s .. 42 s only
  });

  test('implements RawAudioOffsetAware so the coordinator reports offsets', () {
    final s = service(ScriptedWhisperPipeline(const []), RecordingWhisperMelService());
    expect(s, isA<RawAudioOffsetAware>());
    expect(s.needsRawAudio, isTrue);
  });
  test('flush at stop decodes the last words that process() would skip', () async {
    final p = ScriptedWhisperPipeline(['hello', 'hello there', 'hello there friend']);
    final mel = RecordingWhisperMelService();
    final s = service(p, mel);

    await s.process([testAudio(1.0)]);
    await s.process([testAudio(2.0)]);
    // 0.6 s of new audio: below the 1 s step, so process() skips it ...
    expect(await s.process([testAudio(2.6)]), isNull);
    // ... but the flush at stop decodes the whole segment once more.
    final r = await s.flush([testAudio(2.6)]);
    expect(r, isA<SegmentResult>());
    expect(r!.confirmedText, 'hello there friend');
    expect(mel.lengths.last, (2.6 * testSampleRate).round());
    expect(s.confirmedText, ''); // a new segment starts after the flush
    expect(p.calls, 3);
  });

  test('flush skips less than 0.3 s of remaining audio', () async {
    final p = ScriptedWhisperPipeline(['hello']);
    final s = service(p, RecordingWhisperMelService());
    s.skipTo((2 * testSampleRate) ~/ 160); // segment starts at 2 s
    expect(await s.flush([testAudio(2.2)]), isNull);
    expect(p.calls, 0);
  });
}
