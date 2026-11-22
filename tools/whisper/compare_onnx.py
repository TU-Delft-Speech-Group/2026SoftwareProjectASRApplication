"""
Check that a rebuilt Whisper export gives the same outputs as an existing one.

Runs both encoders and both decoders on the same fixed input and prints the
largest difference. Small differences (about 1e-4 or less for FP32) are normal
between export runs with different torch versions; the same tokens matter.

Usage:
    python3 compare_onnx.py --a whisper-small-en-onnx-v2 --b build/small-en/onnx
    python3 compare_onnx.py --a ... --b ... --suffix _int8
"""
import argparse

import numpy as np
import onnxruntime as ort


def run(folder, suffix, mel):
    enc = ort.InferenceSession(f"{folder}/encoder_model{suffix}.onnx")
    dec = ort.InferenceSession(f"{folder}/decoder_model{suffix}.onnx")
    eo = enc.run(None, {"input_features": mel})[0]
    toks = [50258, 50259, 50359, 50363]
    for _ in range(20):
        lg = dec.run(None, {"input_ids": np.array([toks], np.int64), "encoder_hidden_states": eo})[0]
        toks.append(int(lg[0, -1].argmax()))
    return eo, lg, toks


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--a", required=True)
    ap.add_argument("--b", required=True)
    ap.add_argument("--suffix", default="", help="'' for FP32, '_int8' for the INT8 files")
    args = ap.parse_args()
    n_mels = ort.InferenceSession(f"{args.a}/encoder_model{args.suffix}.onnx").get_inputs()[0].shape[1]
    mel = (np.random.default_rng(0).standard_normal((1, n_mels, 3000)) * 0.3).astype(np.float32)
    ea, la, ta = run(args.a, args.suffix, mel)
    eb, lb, tb = run(args.b, args.suffix, mel)
    print(f"encoder max abs diff {np.abs(ea - eb).max():.3g}")
    print(f"decoder logits max abs diff {np.abs(la - lb).max():.3g}")
    print(f"same 20 greedy tokens: {ta == tb}")


if __name__ == "__main__":
    main()
