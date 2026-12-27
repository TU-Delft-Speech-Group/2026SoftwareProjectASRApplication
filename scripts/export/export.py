"""
Export an ESPnet ASR model to ONNX and package it as an .asrmodel file.

Usage:
    python export.py [--tag TAG] [--output OUTPUT] [--max-seq-len N] [--no-package]

Options:
    --tag TAG        HuggingFace model tag (default: YuanyuanZhang/EnglishGigaspeechConformerFBank_M01)
    --output OUTPUT  Output .asrmodel path, or an existing directory in which
                     to write <model_name>.asrmodel (default: cwd)
    --max-seq-len N  Longest input the encoder accepts, in encoder frames
                     (40 ms each with 4x subsampling). Default 3000, about 2 minutes.
    --no-package     Skip packaging; only export ONNX files to the cache directory

Prerequisites:
    pip install --no-build-isolation --no-deps -r requirements.txt
    python apply_patches.py
"""

import argparse
from pathlib import Path

from espnet_onnx.export import ASRModelExport
from espnet_model_zoo.downloader import ModelDownloader

DEFAULT_TAG = "YuanyuanZhang/EnglishGigaspeechConformerFBank_M01"

# The Conformer's positional encoding is built for a fixed length at export
# time. espnet_onnx defaults to 512 encoder frames (about 20 s of audio);
# longer input then fails inside the encoder's self-attention.
DEFAULT_MAX_SEQ_LEN = 3000


def forward_max_seq_len_to_positional_encodings() -> None:
    """Make the encoder's positional encoding use --max-seq-len.

    espnet_onnx builds the encoder by swapping layers (replace_modules) and
    passes the export settings as one `export_config` keyword. The positional
    encoding layers only read a `max_seq_len` keyword, so they silently fall
    back to 512 frames. This wrapper hands them the configured value directly.
    """
    import espnet_onnx.export.asr.models as asr_models

    original = asr_models.replace_modules
    if getattr(original, "forwards_max_seq_len", False):
        return

    def replace_modules(replacements, parent_module, **kwargs):
        max_len = (kwargs.get("export_config") or {}).get("max_seq_len")
        if max_len:
            replacements = [
                {**r, "max_seq_len": max_len}
                if r["to"].__module__.endswith("layers.embed")
                else r
                for r in replacements
            ]
        return original(replacements, parent_module, **kwargs)

    replace_modules.forwards_max_seq_len = True
    asr_models.replace_modules = replace_modules


def check_encoder_length(export_dir: Path, max_seq_len: int) -> None:
    """Stop with an error if the exported encoder fails on long input."""
    import numpy as np
    import onnxruntime as ort

    encoders = sorted(export_dir.rglob("*encoder*.onnx"))
    if not encoders:
        raise FileNotFoundError(f"No encoder ONNX file found under {export_dir}")
    session = ort.InferenceSession(str(encoders[0]), providers=["CPUExecutionProvider"])
    feats_input = session.get_inputs()[0]
    frames = int(max_seq_len * 4 * 0.95)  # 10 ms feature frames, just under the limit
    feats = np.zeros((1, frames, feats_input.shape[-1]), dtype=np.float32)
    try:
        session.run(None, {feats_input.name: feats})
    except Exception as error:
        raise RuntimeError(
            f"Exported encoder fails on {frames / 100:.0f} s of input, so "
            f"--max-seq-len {max_seq_len} did not take effect: {error}"
        ) from error
    print(f"Encoder check passed: {frames / 100:.0f} s of input runs.")


def export_model(tag: str, cache_dir: Path, max_seq_len: int) -> Path:
    downloaded = ModelDownloader().download_and_unpack(tag)
    snapshot_root = Path(downloaded["asr_train_config"]).parent.parent.parent

    bpe_candidates = list(snapshot_root.rglob("bpe.model"))
    if not bpe_candidates:
        raise FileNotFoundError(f"bpe.model not found under {snapshot_root}")
    bpemodel = str(bpe_candidates[0])
    print(f"Using bpemodel: {bpemodel}")

    m = ASRModelExport(cache_dir=cache_dir)
    forward_max_seq_len_to_positional_encodings()
    m.set_export_config(max_seq_len=max_seq_len)
    print(f"Max input length: {max_seq_len} encoder frames")
    print("Starting ONNX export — this will take 5–10 minutes...")
    m.export_from_pretrained(
        tag,
        quantize=False,
        pretrained_config={"bpemodel": bpemodel},
    )
    print("ONNX export complete.")

    tag_dir = cache_dir / tag
    check_encoder_length(tag_dir, max_seq_len)
    return tag_dir


def main() -> None:
    parser = argparse.ArgumentParser(description="Export ESPnet model to .asrmodel")
    parser.add_argument("--tag", default=DEFAULT_TAG, help="HuggingFace model tag")
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output .asrmodel path, or an existing directory to write into",
    )
    parser.add_argument(
        "--max-seq-len",
        type=int,
        default=DEFAULT_MAX_SEQ_LEN,
        help="Longest input in encoder frames (40 ms each with 4x subsampling)",
    )
    parser.add_argument("--no-package", action="store_true", help="Skip packaging step")
    args = parser.parse_args()

    cache_dir = Path.home() / ".cache" / "espnet_onnx"
    cache_dir.mkdir(parents=True, exist_ok=True)

    export_dir = export_model(args.tag, cache_dir, args.max_seq_len)

    if not args.no_package:
        from package_model import package_model

        model_name = args.tag.split("/")[-1]
        output = args.output or Path(f"{model_name}.asrmodel")
        # If --output points at a directory, write into it.
        if output.is_dir():
            output = output / f"{model_name}.asrmodel"
        package_model(export_dir, model_name, output)


if __name__ == "__main__":
    main()
