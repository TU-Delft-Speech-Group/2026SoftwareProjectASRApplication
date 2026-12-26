import 'dart:developer' as dev;

import 'package:asr_application/model/shared/encoder_output.dart';
import 'package:flutter_onnxruntime/flutter_onnxruntime.dart';

import 'espnet_decoder_config.dart';
import 'ort_transformer_decoder_runner.dart';

export 'espnet_decoder_config.dart';

/// Loads the transformer decoder ONNX session and creates per-call
/// [OrtTransformerDecoderRunner] instances for joint CTC+attention decoding.
///
/// One runner is created per [makeRunner] call, wrapping the encoder output
/// from that specific forward pass. The caller is responsible for calling
/// [OrtTransformerDecoderRunner.dispose] once decoding is complete.
class EspnetDecoderService {
  EspnetDecoderService({required EspnetDecoderConfig config})
    : _config = config;

  final EspnetDecoderConfig _config;
  OrtSession? _session;
  int _numLayers = 0;
  int _decoderOutputSize = 0;
  bool _sizeFromModel = false;

  bool get isInitialized => _session != null;

  Future<void> initialize() async {
    if (_session != null) return;
    final runtime = OnnxRuntime();
    final filePath = _config.modelFilePath;
    final session = filePath != null
        ? await runtime.createSession(filePath, options: _config.sessionOptions)
        : await runtime.createSessionFromAsset(
            _config.modelAssetPath!,
            options: _config.sessionOptions,
          );
    // Input layout: [tgt, encoder_out, cache_0 … cache_{n-1}]
    _numLayers = session.inputNames.length - 2;
    final resolved = await _resolveDecoderOutputSize(session);
    _sizeFromModel = resolved != null;
    _decoderOutputSize = resolved ?? _config.decoderOutputSize;
    _session = session;
    dev.log(
      'initialized: ${_config.modelFilePath ?? _config.modelAssetPath} '
      'layers=$_numLayers cacheSize=$_decoderOutputSize '
      '(${_sizeFromModel ? "from model" : "fallback, will check encoder"})',
      name: 'EspnetDecoder',
    );
  }

  /// The decoder cache hidden size is the static last axis of the `cache_*`
  /// inputs (shape `[batch, length, size]`). Returns null when the runtime
  /// reports it as dynamic or not at all, so the caller can fall back to the
  /// encoder output width instead of a fixed value.
  Future<int?> _resolveDecoderOutputSize(OrtSession session) async {
    if (session.inputNames.length < 3) return null;
    final firstCacheName = session.inputNames[2];
    try {
      final info = await session.getInputInfo();
      final cacheInfo = info.firstWhere(
        (e) => e['name'] == firstCacheName,
        orElse: () => const <String, dynamic>{},
      );
      final shape = cacheInfo['shape'];
      dev.log(
        'cache input $firstCacheName shape=$shape',
        name: 'EspnetDecoder',
      );
      if (shape is List && shape.length >= 3) {
        final size = shape[2];
        if (size is int && size > 0) return size;
      }
    } catch (e, st) {
      dev.log('getInputInfo failed: $e', name: 'EspnetDecoder', stackTrace: st);
    }
    return null;
  }

  Future<OrtTransformerDecoderRunner> makeRunner(
    EncoderOutput encoderOutput,
  ) async {
    final session = _session;
    if (session == null) {
      throw StateError('EspnetDecoderService must be initialized first.');
    }
    // ESPnet decoders use attention_dim == encoder output size, so the encoder
    // output's last axis is the right cache width when the model didn't say.
    final width = resolveCacheWidth(
      fromModel: _sizeFromModel ? _decoderOutputSize : null,
      fallback: _decoderOutputSize,
      encoderShape: encoderOutput.shape,
    );
    if (width != _decoderOutputSize) {
      dev.log(
        'cacheSize fallback $_decoderOutputSize != encoder dim $width, '
        'using $width',
        name: 'EspnetDecoder',
      );
      _decoderOutputSize = width;
    }
    dev.log(
      'makeRunner: encoderOut shape=${encoderOutput.shape} '
      'cacheSize=$_decoderOutputSize',
      name: 'EspnetDecoder',
    );
    final encoderOut = await OrtValue.fromList(
      encoderOutput.values,
      encoderOutput.shape,
    );
    return OrtTransformerDecoderRunner(
      session: session,
      encoderOut: encoderOut,
      vocab: _config.vocab,
      numLayers: _numLayers,
      decoderOutputSize: _decoderOutputSize,
    );
  }

  Future<void> dispose() async {
    final session = _session;
    _session = null;
    await session?.close();
  }
}

/// Picks the decoder cache width: the model's reported value if there is one,
/// otherwise the encoder output's last axis (ESPnet decoders use
/// attention_dim == encoder output size), otherwise [fallback].
int resolveCacheWidth({
  int? fromModel,
  required int fallback,
  required List<int> encoderShape,
}) {
  if (fromModel != null && fromModel > 0) return fromModel;
  if (encoderShape.isNotEmpty && encoderShape.last > 0) {
    return encoderShape.last;
  }
  return fallback;
}
