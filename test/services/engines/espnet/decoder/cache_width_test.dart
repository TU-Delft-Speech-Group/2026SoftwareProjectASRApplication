import 'package:asr_application/services/engines/espnet/decoder/espnet_decoder_service.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  group('resolveCacheWidth', () {
    test('uses the width reported by the model', () {
      expect(
        resolveCacheWidth(
          fromModel: 256,
          fallback: 512,
          encoderShape: [1, 49, 256],
        ),
        256,
      );
    });

    test(
      'falls back to encoder width when the model reports none (Dutch CGN)',
      () {
        expect(
          resolveCacheWidth(
            fromModel: null,
            fallback: 512,
            encoderShape: [1, 49, 256],
          ),
          256,
        );
      },
    );

    test('keeps 512 for the English model when the model reports none', () {
      expect(
        resolveCacheWidth(
          fromModel: null,
          fallback: 512,
          encoderShape: [1, 80, 512],
        ),
        512,
      );
    });

    test('uses the configured fallback when nothing else is known', () {
      expect(
        resolveCacheWidth(
          fromModel: null,
          fallback: 512,
          encoderShape: const [],
        ),
        512,
      );
    });
  });
}
