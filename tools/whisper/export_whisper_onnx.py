"""
Export a Hugging Face Whisper model to ONNX (encoder + full decoder), without optimum.

Same export as the one used for whisper-small-en-onnx-v2 (opset 14, TorchScript
exporter, same input/output names and dynamic axes). Model sizes (hidden size,
mel bins) are read from the model config, so small, base and turbo all work.

Usage:
    python3 export_whisper_onnx.py --hf whisper-small-xx-hf --out whisper-small-xx-onnx
Next step: quantize_int8.py --dir <out>
"""
import argparse
import inspect
import os
import shutil

import numpy as np
import torch
from transformers import WhisperForConditionalGeneration


class DecoderWithLMHead(torch.nn.Module):
    """Decoder plus output projection, so the ONNX decoder returns logits."""

    def __init__(self, model):
        super().__init__()
        self.model = model

    def forward(self, input_ids, encoder_hidden_states):
        decoder_out = self.model.model.decoder(
            input_ids=input_ids,
            encoder_hidden_states=encoder_hidden_states,
        )
        return self.model.proj_out(decoder_out.last_hidden_state)


def onnx_export(*args, **kwargs):
    # Newer torch defaults to the dynamo exporter; keep the TorchScript exporter
    # that produced the existing models.
    if "dynamo" in inspect.signature(torch.onnx.export).parameters:
        kwargs["dynamo"] = False
    torch.onnx.export(*args, **kwargs)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hf", required=True, help="Hugging Face model folder (from sb_to_hf.py)")
    ap.add_argument("--out", required=True, help="output folder for the ONNX files")
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    print("Loading model...")
    model = WhisperForConditionalGeneration.from_pretrained(args.hf)
    model.eval()
    n_mels = model.config.num_mel_bins
    d_model = model.config.d_model
    frames = 2 * model.config.max_source_positions      # 3000 for 30 s
    print(f"  {n_mels} mel bins, hidden size {d_model}, {frames} frames")

    print("Exporting encoder...")
    onnx_export(
        model.get_encoder(),
        (torch.randn(1, n_mels, frames),),
        os.path.join(args.out, "encoder_model.onnx"),
        input_names=["input_features"],
        output_names=["last_hidden_state"],
        dynamic_axes={"input_features": {0: "batch"}},
        opset_version=14,
    )

    print("Exporting decoder...")
    wrapper = DecoderWithLMHead(model).eval()
    onnx_export(
        wrapper,
        (torch.tensor([[50258, 50259, 50359, 50363]], dtype=torch.long),
         torch.randn(1, frames // 2, d_model)),
        os.path.join(args.out, "decoder_model.onnx"),
        input_names=["input_ids", "encoder_hidden_states"],
        output_names=["logits"],
        dynamic_axes={
            "input_ids": {0: "batch", 1: "sequence"},
            "encoder_hidden_states": {0: "batch"},
            "logits": {0: "batch", 1: "sequence"},
        },
        opset_version=14,
    )

    for f in ["tokenizer.json", "vocab.json", "merges.txt"]:
        src = os.path.join(args.hf, f)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(args.out, f))

    for f in sorted(os.listdir(args.out)):
        print(f"  {f}: {os.path.getsize(os.path.join(args.out, f)) / 1e6:.1f} MB")

    print("Verifying with onnxruntime...")
    import onnxruntime as ort
    enc = ort.InferenceSession(os.path.join(args.out, "encoder_model.onnx"))
    dec = ort.InferenceSession(os.path.join(args.out, "decoder_model.onnx"))
    eo = enc.run(None, {"input_features": np.zeros((1, n_mels, frames), np.float32)})[0]
    lg = dec.run(None, {"input_ids": np.array([[50258, 50259, 50359, 50363]], np.int64),
                        "encoder_hidden_states": eo})[0]
    print(f"  encoder {eo.shape}, decoder logits {lg.shape}: OK")
    # Newer transformers versions can bake the traced sequence length into the
    # full decoder. The app's KV package does not use this decoder (it uses
    # export_kv_decoder.py), but a full-decoder package would break on token 5.
    try:
        dec.run(None, {"input_ids": np.array([[50258, 50259, 50359, 50363, 50257]], np.int64),
                       "encoder_hidden_states": eo})
        print("  full decoder accepts other sequence lengths: OK")
    except Exception as e:  # noqa: BLE001
        print("  WARNING: the full decoder only works for 4 tokens with this transformers version;"
              " use the KV package (export_kv_decoder.py), not 'package_whisper.py full'.")
        print(f"  ({type(e).__name__}: {str(e).splitlines()[0][:120]})")


if __name__ == "__main__":
    main()
