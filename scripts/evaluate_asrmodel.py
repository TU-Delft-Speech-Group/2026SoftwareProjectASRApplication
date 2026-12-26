#!/usr/bin/env python3
"""Measure the word error rate (WER) of an .asrmodel on a test set.

Follows the same steps as the app: 16 kHz audio -> log-mel features ->
per-utterance mean normalisation -> encoder -> CTC, plus joint CTC/attention
beam search when the model has a decoder. Everything model-specific (special
token ids, decoder width, number of decoder layers) is read from the model.

Test set layout (Kaldi style):
    <data>/text               one line per utterance: "<utterance_id> <reference>"
    <data>/**/<utterance_id>.wav

Example:
    python scripts/evaluate_asrmodel.py \\
        --model ~/disc-models/DutchCGNConformerFBank_M01_v3.asrmodel \\
        --data  ../experiments/data/dutch/DysOne_test
"""
import argparse
import json
import re
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import onnxruntime as ort

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_joint_decoder_reference as frontend  # same audio front-end as the app


# --------------------------------------------------------------------------
# Model
# --------------------------------------------------------------------------

class AsrModel:
    """An unpacked .asrmodel: encoder, CTC layer, optional decoder, vocabulary."""

    def __init__(self, path: Path):
        self._tmp = None
        folder = self._unpack(path)
        manifest = json.loads((folder / "manifest.json").read_text())
        special = manifest.get("vocab", {})

        self.name = manifest.get("model_name", path.stem)
        self.tokens = (folder / "vocab.txt").read_text(encoding="utf-8").splitlines()
        self.blank = special.get("blank_id", 0)
        self.eos = special.get("sos_eos_id", len(self.tokens) - 1)
        self.marker = special.get("word_boundary_marker", "\u2581")
        self.hidden = set(special.get("suppressed_ids", [])) | {
            self.blank, self.eos, special.get("unk_id", 1)}

        options = ort.SessionOptions()
        options.log_severity_level = 3
        load = lambda f: ort.InferenceSession(
            str(folder / f), options, providers=["CPUExecutionProvider"])
        self.encoder = load("encoder.onnx")
        self.ctc = load("ctc.onnx")
        self.decoder = load("decoder.onnx") if (folder / "decoder.onnx").exists() else None
        if self.decoder:
            self.decoder_inputs = [i.name for i in self.decoder.get_inputs()]
            self.num_layers = len(self.decoder_inputs) - 2  # [tgt, memory, cache_0..]

    def _unpack(self, path: Path) -> Path:
        if path.is_dir():
            return path
        self._tmp = tempfile.TemporaryDirectory()
        zipfile.ZipFile(path).extractall(self._tmp.name)
        return Path(self._tmp.name)

    def encode(self, wav: Path):
        """Return encoder output (1, T, D) and CTC log-probabilities (T, V)."""
        feats = frontend.utterance_mvn(
            frontend.log_mel(frontend.load_audio_16k_mono(wav))).astype(np.float32)[None]
        enc = self.encoder.run(None, {self.encoder.get_inputs()[0].name: feats})[0]
        logits = self.ctc.run(None, {self.ctc.get_inputs()[0].name: enc})[0][0]
        return enc, log_softmax(logits.astype(np.float64))

    def cache_width(self, enc) -> int:
        """Decoder cache width from the model, else the encoder output width."""
        width = self.decoder.get_inputs()[2].shape[-1]
        return width if isinstance(width, int) and width > 0 else enc.shape[-1]

    def decoder_step(self, tgt, memory, caches):
        """Run one decoder step for a batch of hypotheses of equal length."""
        names = self.decoder_inputs
        feed = {names[0]: tgt, names[1]: memory, **dict(zip(names[2:], caches))}
        out = self.decoder.run(None, feed)
        return log_softmax(out[0].reshape(len(tgt), -1)), out[1:]

    def to_text(self, ids) -> str:
        pieces = [self.tokens[i] for i in ids if i not in self.hidden]
        return "".join(pieces).replace(self.marker, " ").strip()


def log_softmax(a):
    a = a - a.max(axis=-1, keepdims=True)
    return a - np.log(np.exp(a).sum(axis=-1, keepdims=True))


# --------------------------------------------------------------------------
# Decoding
# --------------------------------------------------------------------------

def greedy_ctc(logp, blank):
    ids, previous = [], None
    for t in logp.argmax(axis=-1):
        if t != previous and t != blank:
            ids.append(int(t))
        previous = t
    return ids


class CtcPrefixScorer:
    """CTC prefix scores for one utterance (same method as ESPnet)."""

    def __init__(self, logp, blank, eos):
        self.x, self.blank, self.eos = logp, blank, eos
        self.initial = np.full((len(logp), 2), -np.inf)
        self.initial[:, 1] = np.cumsum(logp[:, blank])  # all-blank paths

    def score(self, n_tokens, last, r_prev, cands):
        """Prefix scores for extending a hypothesis with each candidate token."""
        x, T = self.x, len(self.x)
        xs = x[:, cands]
        r = np.full((T, 2, len(cands)), -np.inf)
        if n_tokens == 0:
            r[0, 0] = xs[0]
        r_sum = np.logaddexp(r_prev[:, 0], r_prev[:, 1])
        phi = np.repeat(r_sum[:, None], len(cands), axis=1)
        if n_tokens > 0:
            phi[:, cands == last] = r_prev[:, 1:2]  # repeated token needs a blank
        start = max(n_tokens, 1)
        psi = r[start - 1, 0].copy()
        for t in range(start, T):
            r[t, 0] = np.logaddexp(r[t - 1, 0], phi[t - 1]) + xs[t]
            r[t, 1] = np.logaddexp(r[t - 1, 0], r[t - 1, 1]) + x[t, self.blank]
            psi = np.logaddexp(psi, phi[t - 1] + xs[t])
        psi[cands == self.eos] = r_sum[-1]
        return psi, r


@dataclass
class Hypothesis:
    tokens: list        # starts with <sos>
    score: float
    ctc_state: np.ndarray
    ctc_score: float
    caches: list


def joint_beam_search(model, enc, ctc_logp, beam, ctc_weight):
    """Joint CTC/attention beam search, as in ESPnet (no language model)."""
    scorer = CtcPrefixScorer(ctc_logp, model.blank, model.eos)
    width, T = model.cache_width(enc), len(ctc_logp)
    pre_beam = max(1, int(1.5 * beam))
    empty = [np.zeros((1, 0, width), np.float32)] * model.num_layers
    running = [Hypothesis([model.eos], 0.0, scorer.initial, 0.0, empty)]
    ended = []

    for _ in range(T):
        tgt = np.array([h.tokens for h in running], np.int64)
        memory = np.repeat(enc, len(running), axis=0)
        caches = [np.concatenate([h.caches[i] for h in running]) for i in range(model.num_layers)]
        att, new_caches = model.decoder_step(tgt, memory, caches)

        options = []
        for k, h in enumerate(running):
            cands = np.argsort(-att[k])[:pre_beam]
            psi, r = scorer.score(len(h.tokens) - 1, h.tokens[-1], h.ctc_state, cands)
            total = h.score + (1 - ctc_weight) * att[k, cands] + ctc_weight * (psi - h.ctc_score)
            options += [(total[j], k, int(c), psi[j], r[:, :, j]) for j, c in enumerate(cands)]

        options.sort(key=lambda o: -o[0])
        running_next = []
        for score, k, token, psi, r in options[:beam]:
            hyp = Hypothesis(running[k].tokens + [token], score, r, psi,
                             [c[k:k + 1] for c in new_caches])
            (ended if token == model.eos else running_next).append(hyp)
        running = running_next

        # Scores only go down, so stop once no running hypothesis can win.
        if not running or (ended and max(h.score for h in running) <= max(h.score for h in ended)):
            break

    best = max(ended or running, key=lambda h: h.score)
    return [t for t in best.tokens[1:] if t != model.eos]


# --------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------

def normalize(text):
    """Lowercase, drop markers like [FIL] or <unk>, keep letters (any language)."""
    text = re.sub(r"\[[^\]]*\]|<[^>]*>", " ", text.lower())
    return re.sub(r"[^\w']+|_", " ", text).split()


def word_errors(ref, hyp):
    """Return (substitutions, deletions, insertions) of the best alignment."""
    prev = [(j, 0, 0, j) for j in range(len(hyp) + 1)]
    for i, r in enumerate(ref, 1):
        cur = [(i, 0, i, 0)]
        for j, h in enumerate(hyp, 1):
            d, u, l, s = prev[j - 1], prev[j], cur[j - 1], int(r != h)
            cur.append(min((d[0] + s, d[1] + s, d[2], d[3]),
                           (u[0] + 1, u[1], u[2] + 1, u[3]),
                           (l[0] + 1, l[1], l[2], l[3] + 1)))
        prev = cur
    return np.array(prev[-1][1:])


def load_test_set(folder: Path, limit: int):
    text_file = folder / "text"
    if not text_file.exists():
        sys.exit(f"No 'text' file found in {folder}")
    wavs = {w.stem: w for w in folder.rglob("*.wav") if w.stat().st_size > 1000}
    items, missing = [], 0
    for line in text_file.read_text(encoding="utf-8").splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) != 2:
            continue
        if parts[0] in wavs:
            items.append((parts[0], wavs[parts[0]], parts[1]))
        else:
            missing += 1
    if missing:
        print(f"Note: {missing} reference lines have no audio file and are skipped.")
    if not items:
        sys.exit(f"No matching audio files found in {folder}")
    return items[:limit] if limit else items


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Measure WER of an .asrmodel on a test set.")
    ap.add_argument("--model", required=True, type=Path, help=".asrmodel file or unpacked folder")
    ap.add_argument("--data", required=True, type=Path, help="test set folder with a 'text' file")
    ap.add_argument("--beam", type=int, nargs="+", default=[1, 5], help="beam sizes to test")
    ap.add_argument("--ctc-weight", type=float, default=0.3, help="CTC weight in joint decoding")
    ap.add_argument("--limit", type=int, default=0, help="only use the first N utterances")
    ap.add_argument("--save", type=Path, help="write per-utterance results to this TSV file")
    args = ap.parse_args()

    model = AsrModel(args.model.expanduser())
    items = load_test_set(args.data.expanduser(), args.limit)

    modes = {"CTC greedy": None}
    if model.decoder:
        modes.update({f"Joint CTC/attention, beam {b}": b for b in args.beam})

    print(f"Model:    {model.name} ({len(model.tokens)} tokens, sos/eos {model.eos}"
          + (f", decoder {model.num_layers} layers)" if model.decoder else ", CTC only)"))
    print(f"Test set: {args.data} ({len(items)} utterances)")
    print(f"Settings: ctc_weight {args.ctc_weight}, onnxruntime {ort.__version__}\n")

    totals = {m: np.zeros(3, int) for m in modes}
    words, rows, start = 0, [], time.time()
    failed = []
    for n, (utt, wav, ref_text) in enumerate(items, 1):
        try:
            enc, ctc_logp = model.encode(wav)
        except Exception as error:  # e.g. audio longer than the exported encoder allows
            seconds = len(frontend.load_audio_16k_mono(wav)) / 16000
            failed.append((utt, seconds, str(error).splitlines()[0][:120]))
            continue
        ref = normalize(ref_text)
        words += len(ref)
        row = [utt, ref_text]
        for mode, beam in modes.items():
            ids = (greedy_ctc(ctc_logp, model.blank) if beam is None
                   else joint_beam_search(model, enc, ctc_logp, beam, args.ctc_weight))
            hyp_text = model.to_text(ids)
            totals[mode] += word_errors(ref, normalize(hyp_text))
            row.append(hyp_text)
        rows.append(row)
        print(f"\r{n}/{len(items)} utterances", end="", flush=True)

    print(f"\n\n{words} words, {time.time() - start:.0f} s")
    if failed:
        print(f"\nSkipped {len(failed)} utterance(s) the encoder could not process:")
        for utt, seconds, error in failed:
            print(f"  {utt}  ({seconds:.1f} s)  {error}")
    print()
    print(f"{'Decoding':32s} {'WER':>6s}   S / D / I")
    for mode, (s, d, i) in totals.items():
        print(f"{mode:32s} {100 * (s + d + i) / words:5.1f}%   {s} / {d} / {i}")

    if args.save:
        with open(args.save.expanduser(), "w", encoding="utf-8") as f:
            f.write("\t".join(["utterance", "reference", *modes]) + "\n")
            f.writelines("\t".join(r) + "\n" for r in rows)
        print(f"\nPer-utterance results saved to {args.save}")


if __name__ == "__main__":
    main()
