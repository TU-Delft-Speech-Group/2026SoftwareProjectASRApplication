"""Streaming vs non-streaming WER on LibriSpeech test-clean (reproducible).
full   = whole utterance at once
last   = old script: only the final 10 s window is transcribed
commit = 10 s buffer, text kept when the buffer is full (approximation of the app)
Run from the experiments folder: python3 stream_test_v2.py
"""
import argparse, csv, json, os, re, time
from datetime import datetime

import librosa
import numpy as np
import onnxruntime as ort
import soundfile as sf

HERE = os.path.dirname(os.path.abspath(__file__))
LIBRI = os.path.join(HERE, "LibriSpeech", "test-clean")
SR = 16000
CAP = 10 * SR
FORCED = [50258, 50259, 50359, 50363]
EOS = 50257


def all_utterances():
    utts = []
    for spk in sorted(os.listdir(LIBRI)):
        spk_dir = os.path.join(LIBRI, spk)
        if not os.path.isdir(spk_dir):
            continue
        for ch in sorted(os.listdir(spk_dir)):
            ch_dir = os.path.join(spk_dir, ch)
            trans = os.path.join(ch_dir, f"{spk}-{ch}.trans.txt")
            if not os.path.exists(trans):
                continue
            with open(trans) as f:
                for line in f:
                    uid, text = line.strip().split(" ", 1)
                    flac = os.path.join(ch_dir, uid + ".flac")
                    if os.path.exists(flac):
                        utts.append((uid, flac, text.lower()))
    return sorted(utts)


def pick_samples(n_short, n_long, long_min, long_max):
    utts = all_utterances()
    short = utts[:n_short]
    short_ids = {u[0] for u in short}
    candidates = []
    for uid, flac, text in utts:
        if uid in short_ids:
            continue
        d = sf.info(flac).duration
        if long_min < d <= long_max:
            candidates.append((uid, flac, text))
    if n_long and candidates:
        step = len(candidates) / n_long
        long_ = [candidates[int(i * step)] for i in range(n_long)]
    else:
        long_ = []
    return short + long_, len(candidates)


def find_model(name):
    for d in (f"whisper-{name}-onnx/onnx", f"whisper-{name}-onnx"):
        p = os.path.join(HERE, d)
        if os.path.exists(os.path.join(p, "encoder_model.onnx")):
            for v in (os.path.join(p, "vocab.json"), os.path.join(p, "..", "vocab.json")):
                if os.path.exists(v):
                    return p, os.path.normpath(v)
    raise SystemExit(f"model files for whisper-{name} not found")


def normalize(text):
    return re.sub(r"[^a-z0-9 ]", "", text.lower().strip()).strip()


def normalize_whisper(text):
    text = re.sub(r"\[.*?\]|\(.*?\)", "", text)
    return re.sub(r"[^a-z0-9 ]", "", text.lower().strip()).strip()


def edit_errors(ref, hyp):
    r, h = ref.split(), hyp.split()
    d = list(range(len(h) + 1))
    for i in range(1, len(r) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(h) + 1):
            cur = d[j]
            d[j] = prev if r[i - 1] == h[j - 1] else 1 + min(prev, d[j], d[j - 1])
            prev = cur
    return d[len(h)], len(r)


def compute_mel(audio):
    mel = librosa.feature.melspectrogram(y=audio, sr=SR, n_fft=400, hop_length=160, n_mels=80)
    log_mel = np.log10(np.clip(mel, 1e-10, None))
    log_mel = np.maximum(log_mel, log_mel.max() - 8.0)
    log_mel = (log_mel + 4.0) / 4.0
    if log_mel.shape[1] < 3000:
        log_mel = np.pad(log_mel, ((0, 0), (0, 3000 - log_mel.shape[1])))
    else:
        log_mel = log_mel[:, :3000]
    return log_mel[np.newaxis].astype(np.float32)


class Model:
    def __init__(self, name):
        path, vocab = find_model(name)
        self.enc = ort.InferenceSession(os.path.join(path, "encoder_model.onnx"))
        self.dec = ort.InferenceSession(os.path.join(path, "decoder_model.onnx"))
        with open(vocab) as f:
            self.id_to_token = {v: k for k, v in json.load(f).items()}

    def transcribe(self, audio):
        enc_out = self.enc.run(None, {"input_features": compute_mel(audio)})[0]
        tokens = list(FORCED)
        for _ in range(224):
            logits = self.dec.run(None, {"input_ids": np.array([tokens], dtype=np.int64),
                                         "encoder_hidden_states": enc_out})[0]
            last = logits[0, -1, :].copy()
            last[50258:] = -np.inf
            for i in range(len(tokens) - 2):
                if tokens[-2] == tokens[i] and tokens[-1] == tokens[i + 1]:
                    last[tokens[i + 2]] = -np.inf
            t = int(np.argmax(last))
            tokens.append(t)
            if t == EOS:
                break
        text = "".join(self.id_to_token.get(t, "") for t in tokens[len(FORCED):] if t < EOS)
        return text.replace(chr(288), " ").strip()


def stream_last(model, audio):
    buf, hyp = np.zeros(0, np.float32), ""
    for s in range(0, len(audio), SR):
        buf = np.concatenate([buf, audio[s:s + SR]])[-CAP:]
        if len(buf) >= SR:
            hyp = model.transcribe(buf)
    return hyp


def stream_commit(model, audio):
    buf, hyp, committed = np.zeros(0, np.float32), "", []
    for s in range(0, len(audio), SR):
        chunk = audio[s:s + SR]
        if len(buf) + len(chunk) > CAP:
            committed.append(hyp)
            buf, hyp = np.zeros(0, np.float32), ""
        buf = np.concatenate([buf, chunk])
        if len(buf) >= SR:
            hyp = model.transcribe(buf)
    committed.append(hyp)
    return " ".join(t for t in committed if t)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", nargs="+", default=["tiny", "base"])
    ap.add_argument("--n-short", type=int, default=10)
    ap.add_argument("--n-long", type=int, default=6)
    ap.add_argument("--long-min", type=float, default=10.0)
    ap.add_argument("--long-max", type=float, default=20.0)
    ap.add_argument("--modes", nargs="+", default=["full", "last", "commit"])
    args = ap.parse_args()

    samples, n_cand = pick_samples(args.n_short, args.n_long, args.long_min, args.long_max)
    os.makedirs(os.path.join(HERE, "results"), exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = os.path.join(HERE, "results", f"streaming_{stamp}.csv")
    txt_path = os.path.join(HERE, "results", f"streaming_{stamp}.txt")
    rows = []

    print(f"{len(samples)} utterances ({args.n_short} first by id + {args.n_long} of {n_cand} "
          f"between {args.long_min:g} and {args.long_max:g} s)")
    for name in args.models:
        model = Model(name)
        model.transcribe(np.zeros(SR, np.float32))
        for uid, flac, ref in samples:
            audio, sr = sf.read(flac, dtype="float32")
            if sr != SR:
                audio = librosa.resample(audio, orig_sr=sr, target_sr=SR)
            dur = len(audio) / SR
            ref_n = normalize(ref)
            row = {"model": name, "utt": uid, "dur_s": round(dur, 2), "ref_words": len(ref_n.split())}
            fns = {"full": model.transcribe, "last": lambda a: stream_last(model, a),
                   "commit": lambda a: stream_commit(model, a)}
            for mode in args.modes:
                t0 = time.time()
                hyp = normalize_whisper(fns[mode](audio))
                errs, n = edit_errors(ref_n, hyp)
                row[f"{mode}_err"] = errs
                row[f"{mode}_wer"] = round(errs / n, 4) if n else 0.0
                row[f"{mode}_time_s"] = round(time.time() - t0, 2)
                row[f"{mode}_hyp"] = hyp
            rows.append(row)
            print(f"{name} {uid} {dur:5.1f}s  " + "  ".join(f"{m} {row[m + '_wer']:.2f}" for m in args.modes))

    with open(csv_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader(); w.writerows(rows)

    lines = [f"Streaming test {stamp}, LibriSpeech test-clean, greedy + no-repeat 3-gram, Python ONNX Runtime",
             f"Utterances: {len(samples)} ({args.n_short} first by id, {args.n_long} longer than {args.long_min:g} s)", ""]
    for name in args.models:
        for label, keep in (("all", lambda r: True), ("<= 10 s", lambda r: r["dur_s"] <= 10),
                            ("> 10 s", lambda r: r["dur_s"] > 10)):
            sel = [r for r in rows if r["model"] == name and keep(r)]
            if not sel:
                continue
            words = sum(r["ref_words"] for r in sel)
            parts = []
            for mode in args.modes:
                mean = 100 * sum(r[f"{mode}_wer"] for r in sel) / len(sel)
                corpus = 100 * sum(r[f"{mode}_err"] for r in sel) / words
                parts.append(f"{mode}: mean {mean:.1f}%, corpus {corpus:.1f}%")
            lines.append(f"{name:5s} {label:8s} n={len(sel):2d} words={words:4d} | " + " | ".join(parts))
    with open(txt_path, "w") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(f"\nSaved {txt_path}")


if __name__ == "__main__":
    main()
