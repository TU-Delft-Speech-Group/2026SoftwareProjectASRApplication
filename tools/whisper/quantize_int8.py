"""
Dynamic INT8 quantisation of the exported Whisper encoder and decoder.

Same settings as for the app models: weights only, QInt8, MatMul and Gather
(Conv stays FP32: ConvInteger is not supported by all mobile builds).
Writes <name>_int8.onnx next to the FP32 files.

Usage:
    python3 quantize_int8.py --dir whisper-small-xx-onnx
Packaging is separate: package_whisper.py.
"""
import argparse
import os
import time

import numpy as np
import onnx
import onnxruntime as ort
from onnxruntime.quantization import QuantType, quantize_dynamic


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True, help="folder with encoder_model.onnx and decoder_model.onnx")
    args = ap.parse_args()
    d = args.dir

    for name in ["encoder_model", "decoder_model"]:
        src, dst = f"{d}/{name}.onnx", f"{d}/{name}_int8.onnx"
        quantize_dynamic(src, dst, weight_type=QuantType.QInt8, op_types_to_quantize=["MatMul", "Gather"])
        ops = sorted({n.op_type for n in onnx.load(dst, load_external_data=False).graph.node if "Integer" in n.op_type})
        print(f"{name}: {os.path.getsize(src) / 1e6:.0f} MB -> {os.path.getsize(dst) / 1e6:.0f} MB, int ops: {ops}")
        assert "ConvInteger" not in ops

    enc = ort.InferenceSession(f"{d}/encoder_model_int8.onnx")
    dec = ort.InferenceSession(f"{d}/decoder_model_int8.onnx")
    shape = [s if isinstance(s, int) else 1 for s in enc.get_inputs()[0].shape]
    t = time.time()
    eo = enc.run(None, {enc.get_inputs()[0].name: np.zeros(shape, np.float32)})[0]
    te = time.time() - t
    lg = dec.run(None, {"input_ids": np.array([[50258, 50259, 50359, 50363]], np.int64),
                        "encoder_hidden_states": eo})[0]
    print(f"sanity: encoder {eo.shape} in {te:.2f}s, decoder {lg.shape}")


if __name__ == "__main__":
    main()
