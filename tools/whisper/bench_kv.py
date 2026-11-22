"""
Compare the current full-sequence decoder with the new KV-cache decoder on
M01 DysOne utterances: identical outputs?, WER, and speed (RTF).

Usage (experiments folder, venv active):
    python3 bench_kv.py --limit 40          # FP32
    python3 bench_kv.py --limit 40 --int8   # INT8
"""
import argparse, time
from pathlib import Path

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

from eval_m01 import (log_mel, load_set, read_audio, corpus_wer, norm_basic,
                      Whisper, FORCED, EOS, MAX_TOKENS, SR)


class WhisperKV:
    def __init__(self, enc_p, ckv_p, step_p, tok_p):
        self.enc = ort.InferenceSession(enc_p)
        self.enc_in = self.enc.get_inputs()[0].name
        self.ckv = ort.InferenceSession(ckv_p)
        self.step = ort.InferenceSession(step_p)
        self.tok = Tokenizer.from_file(tok_p)

    def _feed(self, t, i, sk, sv, ck, cv):
        return self.step.run(None, {"token": np.array([[t]], np.int64), "pos": np.array([i], np.int64),
                                    "self_k": sk, "self_v": sv, "cross_k": ck, "cross_v": cv})

    def transcribe(self, mel, ngram=3):
        t0 = time.time()
        eo = self.enc.run(None, {self.enc_in: mel})[0]
        ck, cv = self.ckv.run(None, {"encoder_hidden_states": eo})
        L, _, H, _, Dh = ck.shape
        sk = np.zeros((L, 1, H, 1, Dh), np.float32); sv = sk.copy()
        for i, t in enumerate(FORCED):
            logits, sk, sv = self._feed(t, i, sk, sv, ck, cv)
        seq = list(FORCED)
        for _ in range(MAX_TOKENS):
            lg = logits[0].copy()
            if ngram == 3 and len(seq) >= 2:
                p0, p1 = seq[-2], seq[-1]
                for k in range(len(seq) - 2):
                    if seq[k] == p0 and seq[k + 1] == p1:
                        lg[seq[k + 2]] = -np.inf
            nxt = int(np.argmax(lg))
            seq.append(nxt)
            if nxt == EOS:
                break
            logits, sk, sv = self._feed(nxt, len(seq) - 1, sk, sv, ck, cv)
        gen = seq[len(FORCED):]
        text = self.tok.decode([t for t in gen if t < EOS], skip_special_tokens=True).strip()
        return text, len(gen), time.time() - t0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--int8", action="store_true")
    ap.add_argument("--data", default=str(Path.home() / "disc-data"))
    args = ap.parse_args()
    s = "_int8" if args.int8 else ""
    v2, kv = "whisper-small-en-onnx-v2", "whisper-small-en-onnx-kv"
    tok = f"{v2}/tokenizer.json"

    full = Whisper(f"{v2}/encoder_model{s}.onnx", f"{v2}/decoder_model{s}.onnx", tok)
    fast = WhisperKV(f"{v2}/encoder_model{s}.onnx", f"{kv}/cross_kv{s}.onnx", f"{kv}/decoder_step{s}.onnx", tok)

    items = load_set(Path(args.data), "dysone")
    step = max(1, len(items) // args.limit)
    items = items[::step][: args.limit]          # spread over the set (short and long utterances)
    audio = {u: read_audio(p) for u, p, _ in items}
    total_audio = sum(len(a) for a in audio.values()) / SR

    warm = log_mel(next(iter(audio.values())))
    full.transcribe(warm); fast.transcribe(warm)

    same, t_full, t_fast, p_full, p_fast, ntoks = 0, 0.0, 0.0, [], [], 0
    for n, (u, _, ref) in enumerate(items, 1):
        mel = log_mel(audio[u])
        h1, _, s1 = full.transcribe(mel)
        h2, nt, s2 = fast.transcribe(mel)
        same += h1 == h2; t_full += s1; t_fast += s2; ntoks += nt
        p_full.append((ref, h1)); p_fast.append((ref, h2))
        if n % 10 == 0:
            print(f"  {n}/{len(items)}  speedup so far {t_full/t_fast:.1f}x", flush=True)

    print("\n" + "=" * 70)
    print(f"KV-cache benchmark ({'INT8' if args.int8 else 'FP32'}, {len(items)} DysOne utts, "
          f"{total_audio:.0f}s audio, avg {ntoks/len(items):.1f} tokens)")
    print(f"  identical outputs : {same}/{len(items)}")
    print(f"  WER full / KV     : {corpus_wer(p_full, norm_basic)[0]*100:.1f}% / {corpus_wer(p_fast, norm_basic)[0]*100:.1f}%")
    print(f"  RTF full / KV     : {t_full/total_audio:.3f} / {t_fast/total_audio:.3f}")
    print(f"  speedup           : {t_full/t_fast:.1f}x")
    print("=" * 70)


if __name__ == "__main__":
    main()
