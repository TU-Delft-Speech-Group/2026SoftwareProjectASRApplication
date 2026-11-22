"""
Convert a SpeechBrain Whisper checkpoint (whisper.ckpt) to Hugging Face format.

SpeechBrain's Whisper wrapper stores the Hugging Face model's weights under the
same names as WhisperForConditionalGeneration ("model.encoder.*",
"model.decoder.*"), plus its own mel filterbank ("_mel_filters", dropped here).
The output projection (proj_out) is tied to the token embedding, so it is not
in the checkpoint and is re-tied after loading.

The script refuses to save when a weight is missing or unexpected, so a
checkpoint from a different model size fails loudly instead of silently
keeping base weights.

Usage (experiments folder, venv active):
    python3 sb_to_hf.py --ckpt <save/CKPT+.../whisper.ckpt> \
        --base openai/whisper-small --out whisper-small-xx-hf

    # verify against an earlier conversion, tensor by tensor:
    python3 sb_to_hf.py --ckpt ... --base openai/whisper-small \
        --out /tmp/check-hf --compare whisper-small-en-hf

Next step of the pipeline: export_whisper_onnx.py / export_kv_decoder.py --hf <out>.
"""
import argparse
import sys
from pathlib import Path

import torch

ALLOWED_MISSING = {"proj_out.weight"}   # tied to model.decoder.embed_tokens.weight


def load_checkpoint(path):
    sd = torch.load(path, map_location="cpu")
    if not isinstance(sd, dict):
        sys.exit(f"{path}: expected a state dict, got {type(sd).__name__}")
    sd = {k: v for k, v in sd.items() if not k.startswith("_mel")}
    # some SpeechBrain versions wrap once more: "model.model.encoder..."
    if all(k.startswith("model.model.") for k in sd):
        sd = {k[len("model."):]: v for k, v in sd.items()}
    return sd


def compare(out_dir, ref_dir):
    from safetensors.torch import load_file
    a = load_file(str(Path(out_dir) / "model.safetensors"))
    b = load_file(str(Path(ref_dir) / "model.safetensors"))
    only_a, only_b = sorted(set(a) - set(b)), sorted(set(b) - set(a))
    worst, worst_key, differ = 0.0, None, 0
    for k in sorted(set(a) & set(b)):
        if a[k].shape != b[k].shape:
            print(f"  shape differs: {k} {tuple(a[k].shape)} vs {tuple(b[k].shape)}")
            differ += 1
            continue
        d = (a[k].float() - b[k].float()).abs().max().item()
        if d > 0:
            differ += 1
        if d > worst:
            worst, worst_key = d, k
    print(f"compare with {ref_dir}: {len(set(a) & set(b))} common tensors, "
          f"{differ} differ, max abs diff {worst:.3g}"
          + (f" ({worst_key})" if worst_key else ""))
    if only_a or only_b:
        print(f"  only in new: {only_a[:5]}{'...' if len(only_a) > 5 else ''}")
        print(f"  only in reference: {only_b[:5]}{'...' if len(only_b) > 5 else ''}")
    identical = differ == 0 and not only_a and not only_b
    print("IDENTICAL" if identical else "NOT identical")
    return identical


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ckpt", required=True, help="SpeechBrain whisper.ckpt")
    ap.add_argument("--base", default="openai/whisper-small",
                    help="HF model id or folder with the same architecture (config + tokenizer)")
    ap.add_argument("--out", required=True, help="output folder (Hugging Face format)")
    ap.add_argument("--compare", default=None, help="existing HF folder to compare with")
    args = ap.parse_args()

    from transformers import WhisperForConditionalGeneration, WhisperProcessor

    sd = load_checkpoint(args.ckpt)
    print(f"checkpoint: {len(sd)} tensors")
    model = WhisperForConditionalGeneration.from_pretrained(args.base, torch_dtype=torch.float32)

    emb = sd.get("model.decoder.embed_tokens.weight")
    if emb is None:
        sys.exit("checkpoint has no model.decoder.embed_tokens.weight: not a Whisper checkpoint?")
    if emb.shape != model.model.decoder.embed_tokens.weight.shape:
        sys.exit(f"vocab/size mismatch: checkpoint {tuple(emb.shape)} vs base "
                 f"{tuple(model.model.decoder.embed_tokens.weight.shape)} (wrong --base?)")

    missing, unexpected = model.load_state_dict(sd, strict=False)
    bad_missing = [k for k in missing if k not in ALLOWED_MISSING]
    if bad_missing or unexpected:
        sys.exit(f"refusing to save: missing {bad_missing[:5]}, unexpected {list(unexpected)[:5]}")
    model.tie_weights()
    assert torch.equal(model.proj_out.weight, model.model.decoder.embed_tokens.weight)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(out, safe_serialization=True)
    WhisperProcessor.from_pretrained(args.base).save_pretrained(out)
    print(f"saved {out} ({sum(p.numel() for p in model.parameters()) / 1e6:.1f} M parameters)")

    if args.compare:
        ok = compare(out, args.compare)
        sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
