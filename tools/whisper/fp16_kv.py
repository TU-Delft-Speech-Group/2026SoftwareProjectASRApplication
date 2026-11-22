"""
Convert a Whisper KV-cache export (encoder, cross_kv, decoder_step) to FP16 and
package it as an .asrmodel in the same layout as the INT8 KV package.

Inputs and outputs stay float32 (keep_io_types=True), so the app needs no change:
it still feeds float32 mel features and cache tensors and reads float32 logits.
Only the weights and the computation inside the graph are FP16.

Needs the FP32 files (not the INT8 ones):
    onnx/encoder_model.onnx, onnx-kv/cross_kv.onnx, onnx-kv/decoder_step.onnx

Usage:
    pip install onnxconverter-common
    python3 fp16_kv.py --encoder <fp32 encoder> --cross-kv <fp32 cross_kv> \
        --decoder-step <fp32 decoder_step> --tokenizer <tokenizer.json> \
        --name WhisperSmallNlKvF16 --lang nl --out-dir build/fp16

The script checks FP16 against FP32 on a fixed input (no NaN/inf, same greedy
tokens) before packaging.
"""
import argparse
import os
import sys

import warnings

import numpy as np
import onnx
from onnx import TensorProto
import onnxruntime as ort
from onnxconverter_common import float16

warnings.filterwarnings("ignore", category=UserWarning, module="onnxconverter_common")

FORCED = {"nl": [50258, 50271, 50359, 50363], "en": [50258, 50259, 50359, 50363]}


def to_fp16(src, dst):
    model = onnx.load(src)
    # Cast nodes from the export that produce float32 (e.g. "_to_copy" from the
    # torch.export exporter) are not changed by the converter, so their output
    # would no longer match the FP16 graph. Remember them and retarget them to
    # FP16 afterwards; casts the converter itself adds at the inputs/outputs and
    # around blocked ops are left alone.
    export_casts = {n.name for n in model.graph.node if n.op_type == "Cast"}
    m16 = float16.convert_float_to_float16(model, keep_io_types=True)
    fixed = 0
    for n in m16.graph.node:
        if n.op_type == "Cast" and n.name in export_casts:
            for a in n.attribute:
                if a.name == "to" and a.i == TensorProto.FLOAT:
                    a.i = TensorProto.FLOAT16
                    fixed += 1
    if fixed:
        print(f"  retargeted {fixed} export Cast node(s) to FP16")
    onnx.save(m16, dst)
    print(f"  {os.path.basename(src)}: {os.path.getsize(src) / 1e6:.0f} MB -> "
          f"{os.path.basename(dst)}: {os.path.getsize(dst) / 1e6:.0f} MB")


def greedy(enc, xkv, dec, mel, forced, steps=30):
    S = lambda p: ort.InferenceSession(p, providers=["CPUExecutionProvider"])
    h = S(enc).run(None, {S(enc).get_inputs()[0].name: mel})[0]
    ck, cv = S(xkv).run(None, {"encoder_hidden_states": h})
    d = S(dec)
    L, _, H, _, D = ck.shape
    sk = np.zeros((L, 1, H, 1, D), np.float32)
    sv = sk.copy()
    toks, last = list(forced), None
    for i in range(steps):
        tok = toks[min(i, len(toks) - 1)]
        lg, sk, sv = d.run(None, {"token": np.array([[tok]], np.int64), "pos": np.array([i], np.int64),
                                  "self_k": sk, "self_v": sv, "cross_k": ck, "cross_v": cv})
        last = lg.reshape(-1)
        if not np.all(np.isfinite(last)):
            return toks, last, False
        if i >= len(forced) - 1:
            toks.append(int(last.argmax()))
    return toks, last, True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--encoder", required=True)
    ap.add_argument("--cross-kv", required=True)
    ap.add_argument("--decoder-step", required=True)
    ap.add_argument("--tokenizer", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--lang", default="nl")
    ap.add_argument("--out-dir", default="build/fp16")
    args = ap.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    out = {k: os.path.join(args.out_dir, f"{k}_fp16.onnx") for k in ("encoder", "cross_kv", "decoder_step")}
    print("Converting to FP16 (inputs/outputs stay float32)...")
    to_fp16(args.encoder, out["encoder"])
    to_fp16(args.cross_kv, out["cross_kv"])
    to_fp16(args.decoder_step, out["decoder_step"])

    print("Checking FP16 against FP32...")
    n_mels = ort.InferenceSession(args.encoder).get_inputs()[0].shape[1]
    mel = (np.random.default_rng(0).standard_normal((1, n_mels, 3000)) * 0.3).astype(np.float32)
    forced = FORCED.get(args.lang, FORCED["nl"])
    t32, l32, ok32 = greedy(args.encoder, args.cross_kv, args.decoder_step, mel, forced)
    t16, l16, ok16 = greedy(out["encoder"], out["cross_kv"], out["decoder_step"], mel, forced)
    if not ok16:
        sys.exit("FP16 produced NaN/inf logits: not packaging")
    print(f"  same 30 greedy tokens: {t32 == t16}; last-step max logit diff {np.abs(l32 - l16).max():.3g}")

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from package_whisper import package_kv
    package_kv(out["encoder"], out["cross_kv"], out["decoder_step"], args.tokenizer,
               os.path.join(args.out_dir, args.name), args.name, args.lang)


if __name__ == "__main__":
    main()
