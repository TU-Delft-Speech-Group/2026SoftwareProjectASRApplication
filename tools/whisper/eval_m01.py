"""
Evaluate Whisper ONNX models on the M01 English test data (DysOne test set
and real-environment recordings).

v2: per-model mel bands (80 or 128, from preprocessor_config.json) and special
tokens looked up by name in each model's tokenizer.json (large-v3 shifts IDs),
KV-cache models, optional VAD, --lang.

Runs fully locally. Per-utterance hypotheses go to <data>/results/ (confidential,
keep out of git). Only aggregate numbers are printed.

Usage (experiments folder, venv active):
    python3 eval_m01.py --limit 10                              # smoke test
    python3 eval_m01.py --models small-vanilla medium large-v3-turbo
"""
import argparse, gc, glob, json, os, re, sys, time
from pathlib import Path

import unicodedata

import numpy as np
import onnxruntime as ort
import soundfile as sf
import torch

# --------------------------------------------------------------------------
# Models: "encoder|decoder" (full decoder) or "encoder|cross_kv|decoder_step" (KV cache)
# --------------------------------------------------------------------------
MODELS = {
    "tiny":             "whisper-tiny-onnx/encoder_model.onnx|whisper-tiny-onnx/decoder_model.onnx",
    "base":             "whisper-base-onnx/onnx/encoder_model.onnx|whisper-base-onnx/onnx/decoder_model.onnx",
    "small-vanilla":    "whisper-small-onnx/onnx/encoder_model.onnx|whisper-small-onnx/onnx/decoder_model.onnx",
    "medium":           "whisper-medium-onnx/onnx/encoder_model.onnx|whisper-medium-onnx/onnx/decoder_model.onnx",
    "large-v3-turbo":   "whisper-large-v3-turbo-onnx/onnx/encoder_model.onnx|whisper-large-v3-turbo-onnx/onnx/decoder_model.onnx",
    "small-ft-fp32":    "whisper-small-en-onnx-v2/encoder_model.onnx|whisper-small-en-onnx-v2/decoder_model.onnx",
    "small-ft-int8":    "whisper-small-en-onnx-v2/encoder_model_int8.onnx|whisper-small-en-onnx-v2/decoder_model_int8.onnx",
    "small-ft-fp32-kv": "whisper-small-en-onnx-v2/encoder_model.onnx|whisper-small-en-onnx-kv/cross_kv.onnx|whisper-small-en-onnx-kv/decoder_step.onnx",
    "small-nl-int8":    "whisper-small-nl-onnx/encoder_model_int8.onnx|whisper-small-nl-onnx/decoder_model_int8.onnx",
    "small-nl-m0102-int8": "whisper-small-nl-m0102-onnx/encoder_model_int8.onnx|whisper-small-nl-m0102-onnx/decoder_model_int8.onnx",
    "turbo-nl-m0102-int8": "whisper-turbo-nl-m0102-onnx/encoder_model_int8.onnx|whisper-turbo-nl-m0102-onnx/decoder_model_int8.onnx",
    "small-nl-m0102-int8-kv": "whisper-small-nl-m0102-onnx/encoder_model_int8.onnx|whisper-small-nl-m0102-onnx-kv/cross_kv_int8.onnx|whisper-small-nl-m0102-onnx-kv/decoder_step_int8.onnx",
    "base-nl-m0102-int8-kv": "whisper-base-nl-m0102-kv/encoder.onnx|whisper-base-nl-m0102-kv/cross_kv.onnx|whisper-base-nl-m0102-kv/decoder.onnx",
    "small-ft-int8-kv": "whisper-small-en-onnx-v2/encoder_model_int8.onnx|whisper-small-en-onnx-kv/cross_kv_int8.onnx|whisper-small-en-onnx-kv/decoder_step_int8.onnx",
}
FALLBACK_DIR = "whisper-small-en-onnx-v2"          # tokenizer for models whose folder has none (same v2 vocab)
SB_WER_FILE = "whisper-small-en/wer_whisper_test.txt"

SETS = {
    "dysone":  ("Eng_DysOne_test", "Eng_DysOne_test/text"),
    "realenv": ("M01EnglishRealEnvironment", "M01EnglishRealEnvironment/English/Spon0513/text"),
    "dysone-nl":  ("DysOne_test", "DysOne_test/text"),
    "dysone-nl-m02": ("M02Dutch_test_noPII", "M02Dutch_test_noPII/text"),
    "realenv-nl": ("ReadEnvironment", "ReadEnvironment/Dutch/Spon0513/text"),
}

# v2-vocab defaults (kept for bench_kv.py); real runs use per-model tokens
FORCED = [50258, 50259, 50359, 50363]
EOS = 50257
MAX_TOKENS = 224
SR, N_FFT, HOP, N_SAMPLES = 16000, 400, 160, 480000


# --------------------------------------------------------------------------
# Model metadata from its own config files
# --------------------------------------------------------------------------
def find_up(start_dir, name):
    for d in (start_dir, os.path.dirname(start_dir)):
        p = os.path.join(d, name)
        if os.path.exists(p):
            return p
    return None


def model_meta(enc_path, lang):
    d = os.path.dirname(enc_path)
    tok = find_up(d, "tokenizer.json")
    if tok is None:
        tok = os.path.join(FALLBACK_DIR, "tokenizer.json")
        print(f"  (no tokenizer.json next to {enc_path}; using {tok})")
    pre = find_up(d, "preprocessor_config.json")
    n_mels = json.load(open(pre)).get("feature_size", 80) if pre else 80
    added = {t["content"]: t["id"] for t in json.load(open(tok, encoding="utf-8"))["added_tokens"]}
    need = ["<|startoftranscript|>", f"<|{lang}|>", "<|transcribe|>", "<|notimestamps|>", "<|endoftext|>"]
    missing = [t for t in need if t not in added]
    if missing:
        sys.exit(f"{tok}: missing special tokens {missing}")
    forced = [added[t] for t in need[:4]]
    return tok, n_mels, forced, added["<|endoftext|>"]


# --------------------------------------------------------------------------
# Whisper log-mel (HF WhisperFeatureExtractor order: pad to 30 s -> STFT
# (center, reflect) -> drop last frame -> log10 -> normalize)
# --------------------------------------------------------------------------
try:
    import librosa
except ImportError:
    sys.exit("librosa missing: pip install librosa")

_FB, WINDOW = {}, torch.hann_window(N_FFT)


def log_mel(audio: np.ndarray, n_mels: int = 80) -> np.ndarray:
    if n_mels not in _FB:
        _FB[n_mels] = torch.from_numpy(librosa.filters.mel(sr=SR, n_fft=N_FFT, n_mels=n_mels)).float()
    a = torch.from_numpy(audio[:N_SAMPLES].astype(np.float32))
    a = torch.nn.functional.pad(a, (0, N_SAMPLES - a.shape[0]))
    stft = torch.stft(a, N_FFT, HOP, window=WINDOW, return_complex=True)
    power = stft[..., :-1].abs() ** 2
    log = torch.clamp(_FB[n_mels] @ power, min=1e-10).log10()
    log = torch.maximum(log, log.max() - 8.0)
    log = (log + 4.0) / 4.0
    return log.numpy()[None].astype(np.float32)          # (1, n_mels, 3000)


# --------------------------------------------------------------------------
# Text normalization + WER
# --------------------------------------------------------------------------
def norm_basic(s: str) -> str:
    s = unicodedata.normalize("NFC", s)
    s = re.sub(r"[^\w' ]+|_", " ", s.lower())   # \w keeps accented letters (Dutch: é, ë, ï)
    return re.sub(r"\s+", " ", s).strip()


try:
    from transformers.models.whisper.english_normalizer import BasicTextNormalizer, EnglishTextNormalizer
    _pre = argparse.ArgumentParser(add_help=False)
    _pre.add_argument("--lang", default="en")
    _NORM_LANG = _pre.parse_known_args()[0].lang
    _wn = EnglishTextNormalizer({}) if _NORM_LANG == "en" else BasicTextNormalizer()
    print(f"whisper-norm: {type(_wn).__name__} (lang={_NORM_LANG})")
    def norm_whisper(s: str) -> str:
        return re.sub(r"\s+", " ", _wn(s)).strip()
except Exception:
    norm_whisper = None


def edit_ops(r, h):
    n, m = len(r), len(h)
    d = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1): d[i][0] = i
    for j in range(m + 1): d[0][j] = j
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            d[i][j] = min(d[i-1][j] + 1, d[i][j-1] + 1, d[i-1][j-1] + (r[i-1] != h[j-1]))
    i, j, S, D, I = n, m, 0, 0, 0
    while i > 0 or j > 0:
        if i > 0 and j > 0 and d[i][j] == d[i-1][j-1] + (r[i-1] != h[j-1]):
            S += r[i-1] != h[j-1]; i -= 1; j -= 1
        elif i > 0 and d[i][j] == d[i-1][j] + 1:
            D += 1; i -= 1
        else:
            I += 1; j -= 1
    return S, D, I


def corpus_wer(pairs, norm):
    S = D = I = N = 0
    for ref, hyp in pairs:
        r, h = norm(ref).split(), norm(hyp).split()
        if not r:
            continue
        s, d, i = edit_ops(r, h)
        S += s; D += d; I += i; N += len(r)
    return (S + D + I) / max(N, 1), S, D, I, N


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------
def load_set(data_dir: Path, name: str):
    audio_dir, text_file = SETS[name]
    wavs = {Path(p).stem: p for p in glob.glob(str(data_dir / audio_dir / "**/*.wav"), recursive=True)
            if "__MACOSX" not in p}
    refs = {}
    for line in open(data_dir / text_file, encoding="utf-8"):
        parts = line.strip().split(maxsplit=1)
        if parts:
            refs[parts[0]] = parts[1] if len(parts) > 1 else ""
    ids = sorted(set(wavs) & set(refs))
    print(f"[{name}] {len(ids)} utterances (refs without audio: {len(set(refs) - set(wavs))}, "
          f"audio without ref: {len(set(wavs) - set(refs))})")
    return [(u, wavs[u], refs[u]) for u in ids]


def read_audio(path):
    a, sr = sf.read(path, dtype="float32")
    if a.ndim > 1:
        a = a.mean(axis=1)
    assert sr == SR, f"{path}: expected 16 kHz, got {sr}"
    return a


def parse_speechbrain(path):
    if not os.path.exists(path):
        return {}
    lines = open(path, encoding="utf-8").read().splitlines()
    out = {}
    clean = lambda s: " ".join(t.strip() for t in s.split(";") if t.strip() and t.strip() != "<eps>")
    for i, l in enumerate(lines):
        m = re.match(r"^(M01-\S+?),\s*%WER", l)
        if m and i + 3 < len(lines):
            out[m.group(1)] = (clean(lines[i + 1]), clean(lines[i + 3]))
    return out


def apply_vad(audio, mode, threshold, pad_ms):
    from silero_vad import load_silero_vad, get_speech_timestamps
    vad = load_silero_vad(onnx=True)
    out, kept, nospeech = {}, 0, 0
    gap = np.zeros(int(0.1 * SR), np.float32)
    for u, a in audio.items():
        ts = get_speech_timestamps(torch.from_numpy(a), vad, sampling_rate=SR,
                                   threshold=threshold, speech_pad_ms=pad_ms)
        if not ts:
            out[u] = a; nospeech += 1
        elif mode == "trim":
            out[u] = a[ts[0]["start"]: ts[-1]["end"]]
        else:
            parts = []
            for t in ts:
                parts += [a[t["start"]: t["end"]], gap]
            out[u] = np.concatenate(parts[:-1])
        kept += len(out[u])
    total = sum(len(a) for a in audio.values())
    print(f"  VAD {mode} (thr {threshold}, pad {pad_ms} ms): kept {100 * kept / total:.0f}% of audio, "
          f"no speech in {nospeech}/{len(audio)} clips")
    return out


# --------------------------------------------------------------------------
# Models
# --------------------------------------------------------------------------
def ban_repeat_trigram(logits, seq):
    if len(seq) >= 2:
        p0, p1 = seq[-2], seq[-1]
        for k in range(len(seq) - 2):
            if seq[k] == p0 and seq[k + 1] == p1:
                logits[seq[k + 2]] = -np.inf


class Whisper:
    """Full-sequence decoder (re-runs all tokens every step)."""
    def __init__(self, enc_path, dec_path, tok_path, lang="en", n_mels=None, forced=None, eos=None):
        from tokenizers import Tokenizer
        self.enc = ort.InferenceSession(enc_path)
        self.dec = ort.InferenceSession(dec_path)
        self.enc_in = self.enc.get_inputs()[0].name
        names = [x.name for x in self.dec.get_inputs()]
        self.ids_in = next(n for n in names if "input_ids" in n)
        self.hid_in = next(n for n in names if "encoder" in n)
        extra = set(names) - {self.ids_in, self.hid_in}
        if extra:
            sys.exit(f"{dec_path} has extra inputs {extra} (merged/with-past decoder?) - use decoder_model.onnx")
        self.tok = Tokenizer.from_file(tok_path)
        self.n_mels = n_mels or 80
        self.forced = forced or FORCED
        self.eos = eos or EOS

    def transcribe(self, mel, ngram=3):
        t0 = time.time()
        enc_out = self.enc.run(None, {self.enc_in: mel})[0]
        pre = getattr(self, "prefix", [])  # PROMPT_PATCH
        seq = pre + list(self.forced)
        for _ in range(MAX_TOKENS):
            logits = self.dec.run(None, {self.ids_in: np.array([seq], np.int64),
                                         self.hid_in: enc_out})[0][0, -1].copy()
            if ngram == 3:
                ban_repeat_trigram(logits, seq[len(pre):])
            nxt = int(np.argmax(logits))
            seq.append(nxt)
            if nxt == self.eos:
                break
        gen = seq[len(getattr(self, "prefix", [])) + len(self.forced):]
        text = self.tok.decode([t for t in gen if t < self.eos], skip_special_tokens=True).strip()
        return text, len(gen), time.time() - t0


class WhisperKV:
    """KV-cache decoder (cross_kv once per clip, decoder_step once per token)."""
    def __init__(self, enc_path, ckv_path, step_path, tok_path, lang="en", n_mels=None, forced=None, eos=None):
        from tokenizers import Tokenizer
        self.enc = ort.InferenceSession(enc_path)
        self.enc_in = self.enc.get_inputs()[0].name
        self.ckv = ort.InferenceSession(ckv_path)
        self.step = ort.InferenceSession(step_path)
        self.tok = Tokenizer.from_file(tok_path)
        self.n_mels = n_mels or 80
        self.forced = forced or FORCED
        self.eos = eos or EOS

    def _feed(self, t, i, sk, sv, ck, cv):
        return self.step.run(None, {"token": np.array([[t]], np.int64), "pos": np.array([i], np.int64),
                                    "self_k": sk, "self_v": sv, "cross_k": ck, "cross_v": cv})

    def transcribe(self, mel, ngram=3):
        t0 = time.time()
        eo = self.enc.run(None, {self.enc_in: mel})[0]
        ck, cv = self.ckv.run(None, {"encoder_hidden_states": eo})
        L, _, H, _, Dh = ck.shape
        sk = np.zeros((L, 1, H, 1, Dh), np.float32); sv = sk.copy()
        pre = getattr(self, "prefix", [])
        for i, t in enumerate(pre + list(self.forced)):
            logits, sk, sv = self._feed(t, i, sk, sv, ck, cv)
        seq = pre + list(self.forced)
        for _ in range(MAX_TOKENS):
            lg = logits[0].copy()
            if ngram == 3:
                ban_repeat_trigram(lg, seq[len(pre):])
            nxt = int(np.argmax(lg))
            seq.append(nxt)
            if nxt == self.eos:
                break
            logits, sk, sv = self._feed(nxt, len(seq) - 1, sk, sv, ck, cv)
        gen = seq[len(getattr(self, "prefix", [])) + len(self.forced):]
        text = self.tok.decode([t for t in gen if t < self.eos], skip_special_tokens=True).strip()
        return text, len(gen), time.time() - t0


def set_prompt(model, text, max_tokens=200):
    """Whisper previous-text prompt: <|startofprev|> + ' ' + text, before <|startoftranscript|>."""
    if not text:
        model.prefix = []
        return
    sop = model.tok.token_to_id("<|startofprev|>")
    ids = model.tok.encode(" " + text.strip(), add_special_tokens=False).ids[-max_tokens:]
    model.prefix = [sop] + ids
    print(f"  prompt: {len(ids)} tokens: {text.strip()[:80]}{'...' if len(text.strip()) > 80 else ''}")


def cer(pairs, norm):
    """Character error rate on normalized text with spaces removed
    (so compound splits like 'normaal verdeling' are not penalized)."""
    E = N = 0
    for ref, hyp in pairs:
        r, h = list(norm(ref).replace(" ", "")), list(norm(hyp).replace(" ", ""))
        if not r:
            continue
        E += sum(edit_ops(r, h)); N += len(r)
    return E / max(N, 1)


def load_model(name, lang):
    paths = MODELS[name].split("|")
    missing = [p for p in paths if not os.path.exists(p)]
    if missing:
        print(f"  skip {name}: files not found {missing}")
        return None
    tok, n_mels, forced, eos = model_meta(paths[0], lang)
    print(f"  {name}: {n_mels} mels, forced tokens {forced}, eos {eos}")
    cls = WhisperKV if len(paths) == 3 else Whisper
    return cls(*paths, tok, lang=lang, n_mels=n_mels, forced=forced, eos=eos)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=str(Path.home() / "disc-data"))
    ap.add_argument("--models", nargs="+", default=["tiny", "base", "small-ft-int8-kv"])
    ap.add_argument("--sets", nargs="+", default=list(SETS))
    ap.add_argument("--lang", default="en")
    ap.add_argument("--limit", type=int, default=0, help="only first N utterances per set (smoke test)")
    ap.add_argument("--ngram", type=int, default=3, choices=[0, 3], help="3 = no-repeat-3gram (as in app), 0 = plain greedy")
    ap.add_argument("--vad", choices=["trim", "concat"], default=None)
    ap.add_argument("--vad-threshold", type=float, default=0.4)
    ap.add_argument("--vad-pad-ms", type=int, default=200)
    ap.add_argument("--prompt", default="", help="Whisper text prompt (e.g. domain vocabulary)")
    ap.add_argument("--prompt-file", default="", help="read the prompt from a text file")
    args = ap.parse_args()
    prompt = open(args.prompt_file, encoding="utf-8").read().replace("\n", " ") if args.prompt_file else args.prompt

    data_dir = Path(args.data)
    out_dir = data_dir / "results"
    out_dir.mkdir(exist_ok=True)
    sb = parse_speechbrain(SB_WER_FILE)
    if sb:
        print(f"SpeechBrain reference file: {len(sb)} utts, re-scored WER "
              f"{corpus_wer(sb.values(), norm_basic)[0]*100:.2f}% (reported 24.26%)")

    summary = []
    for set_name in args.sets:
        items = load_set(data_dir, set_name)
        if args.limit:
            items = items[: args.limit]
        audio = {u: read_audio(p) for u, p, _ in items}
        total_audio = sum(len(a) for a in audio.values()) / SR       # RTF vs original length
        if args.vad:
            audio = apply_vad(audio, args.vad, args.vad_threshold, args.vad_pad_ms)

        for model_name in args.models:
            model = load_model(model_name, args.lang)
            if model is None:
                continue
            set_prompt(model, prompt)
            label = model_name + (f"+vad-{args.vad}{args.vad_threshold}" if args.vad else "") + ("+prompt" if prompt else "")
            rows, pairs, total_t, maxed = [], [], 0.0, 0
            t_start = time.time()
            for n, (u, _, ref) in enumerate(items, 1):
                hyp, ntok, secs = model.transcribe(log_mel(audio[u], model.n_mels), args.ngram)
                total_t += secs
                maxed += ntok >= MAX_TOKENS
                pairs.append((ref, hyp))
                rows.append(f"{u}\t{ref}\t{hyp}\t{ntok}\t{secs:.2f}")
                if n % 25 == 0 or n == len(items):
                    el = time.time() - t_start
                    print(f"  {set_name}/{label}: {n}/{len(items)}  ({el/60:.1f} min, ETA {el/n*(len(items)-n)/60:.1f} min)", flush=True)

            (out_dir / f"{set_name}_{label}_ng{args.ngram}.tsv").write_text(
                "id\tref\thyp\tntokens\tsecs\n" + "\n".join(rows) + "\n", encoding="utf-8")

            wer_b, S, D, I, N = corpus_wer(pairs, norm_basic)
            wer_w = corpus_wer(pairs, norm_whisper)[0] if norm_whisper else float("nan")
            line = (f"{set_name:8s} {label:16s} WER {wer_b*100:5.1f}% (whisper-norm {wer_w*100:5.1f}%)  "
                    f"S/D/I {S}/{D}/{I} of {N} words  RTF {total_t/total_audio:.2f}  "
                    f"hit-max-tokens {maxed}/{len(items)}")
            single = [(r, h) for r, h in pairs if len(norm_basic(r).split()) == 1]
            multi = [(r, h) for r, h in pairs if len(norm_basic(r).split()) > 1]
            line += f"\n{'':26s}CER {cer(pairs, norm_basic)*100:5.1f}%"
            if single:
                line += (f"  | single-word: WER {corpus_wer(single, norm_basic)[0]*100:5.1f}% "
                         f"CER {cer(single, norm_basic)*100:5.1f}% ({len(single)} utts)"
                         f"  | sentences: WER {corpus_wer(multi, norm_basic)[0]*100:5.1f}% "
                         f"CER {cer(multi, norm_basic)*100:5.1f}% ({len(multi)} utts)")
            if set_name == "dysone" and sb:
                common = [(sb[u][1], h) for (u, _, _), (_, h) in zip(items, pairs) if u in sb]
                if common:
                    line += f"  vs-SpeechBrain-hyp {corpus_wer(common, norm_basic)[0]*100:.1f}%"
            summary.append(line)
            print("  " + line, flush=True)
            del model; gc.collect()

    print("\n" + "=" * 100)
    print(f"SUMMARY (ngram={args.ngram}, lang={args.lang}{', limit=' + str(args.limit) if args.limit else ''})")
    for l in summary:
        print(l)
    print("=" * 100)
    with open(out_dir / "summary.txt", "a") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M ") + f"ngram={args.ngram} lang={args.lang} limit={args.limit}\n")
        f.write("\n".join(summary) + "\n\n")


if __name__ == "__main__":
    main()
