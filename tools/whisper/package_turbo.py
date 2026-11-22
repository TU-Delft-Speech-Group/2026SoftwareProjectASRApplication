"""
Check, test and package the fine-tuned Whisper-turbo ONNX export for DISC.

Usage (experiments folder, venv active):
    python3 package_turbo.py check             # inputs/outputs, token ids, one silent decode
    python3 package_turbo.py mic               # live test from the microphone, Ctrl+C to stop
    python3 package_turbo.py wav FILE.wav      # test one file
    python3 package_turbo.py package           # write WhisperTurboNlM0102Q8.asrmodel

Turbo (large-v3) differs from small: 128 mel bins instead of 80, and the
special tokens after the language list are shifted by one (vocab 51866).
This script reads every id from tokenizer.json instead of hard-coding them.
"""
import hashlib, json, os, sys, time, zipfile

import numpy as np
import onnxruntime as ort

SRC = "whisper-turbo-nl-m0102-onnx"
ENC, DEC = f"{SRC}/encoder_model_int8.onnx", f"{SRC}/decoder_model_int8.onnx"
NAME, LANG = "WhisperTurboNlM0102Q8", "nl"
SR, N_FFT, N_SAMPLES, MAX_TOKENS = 16000, 400, 480000, 224


def special_ids():
    tok = json.load(open(f"{SRC}/tokenizer.json"))
    ids = {t["content"]: t["id"] for t in tok.get("added_tokens", [])}
    need = ["<|endoftext|>", "<|startoftranscript|>", f"<|{LANG}|>", "<|transcribe|>", "<|notimestamps|>"]
    missing = [n for n in need if n not in ids]
    if missing:
        sys.exit(f"tokenizer.json has no {missing}")
    return {n: ids[n] for n in need}


def n_mels():
    cfg = json.load(open(f"{SRC}/config.json"))
    return int(cfg.get("num_mel_bins", 128))


def mel_filters(nm):
    import librosa
    return librosa.filters.mel(sr=SR, n_fft=N_FFT, n_mels=nm)  # (nm, 201), same as Whisper


def log_mel(audio, fb):
    import librosa
    a = np.zeros(N_SAMPLES, np.float32)
    a[:min(len(audio), N_SAMPLES)] = audio[:N_SAMPLES]
    stft = librosa.stft(a, n_fft=N_FFT, hop_length=160, window="hann", center=True, pad_mode="reflect")
    power = np.abs(stft[:, :-1]) ** 2
    log = np.log10(np.clip(fb @ power, 1e-10, None))
    log = np.maximum(log, log.max() - 8.0)
    return ((log + 4.0) / 4.0)[None].astype(np.float32)


class Turbo:
    def __init__(self, threads=0):
        so = ort.SessionOptions()
        if threads:
            so.intra_op_num_threads = threads
        self.enc = ort.InferenceSession(ENC, so, providers=["CPUExecutionProvider"])
        self.dec = ort.InferenceSession(DEC, so, providers=["CPUExecutionProvider"])
        self.ids = special_ids()
        self.fb = mel_filters(n_mels())
        from tokenizers import Tokenizer
        self.tok = Tokenizer.from_file(f"{SRC}/tokenizer.json")
        self.forced = [self.ids["<|startoftranscript|>"], self.ids[f"<|{LANG}|>"],
                       self.ids["<|transcribe|>"], self.ids["<|notimestamps|>"]]
        self.eot = self.ids["<|endoftext|>"]
        names = [i.name for i in self.dec.get_inputs()]
        if names[:2] != ["input_ids", "encoder_hidden_states"]:
            print(f"WARNING: decoder inputs are {names}; the app expects input_ids, encoder_hidden_states")

    def transcribe(self, audio):
        t0 = time.time()
        mel = log_mel(audio, self.fb)
        t1 = time.time()
        eo = self.enc.run(None, {self.enc.get_inputs()[0].name: mel})[0]
        t2 = time.time()
        seq = list(self.forced)
        for _ in range(MAX_TOKENS):
            lg = self.dec.run(None, {"input_ids": np.array([seq], np.int64),
                                     "encoder_hidden_states": eo})[0][0, -1].copy()
            if len(seq) >= 2:  # no-repeat 3-gram, as in the app
                p0, p1 = seq[-2], seq[-1]
                for k in range(len(seq) - 2):
                    if seq[k] == p0 and seq[k + 1] == p1:
                        lg[seq[k + 2]] = -np.inf
            nxt = int(np.argmax(lg))
            if nxt == self.eot:
                break
            seq.append(nxt)
        t3 = time.time()
        gen = [t for t in seq[len(self.forced):] if t < self.eot]
        text = self.tok.decode(gen, skip_special_tokens=True).strip()
        return text, (t1 - t0) * 1e3, (t2 - t1) * 1e3, (t3 - t2) * 1e3, len(gen), (t3 - t0) * 1e3


def show(audio, r):
    text, mel, enc, dec, n, tot = r
    s = len(audio) / SR
    print(f"TURBO: {s:.1f}s audio | mel {mel:.0f}ms | encoder {enc:.0f}ms | decoder {dec:.0f}ms "
          f"({n} tokens) | total {tot:.0f}ms | RTF {tot / 1e3 / s:.2f} | \"{text}\"")


def cmd_check():
    print(f"mel bins: {n_mels()}")
    print("token ids:", special_ids())
    e = ort.InferenceSession(ENC, providers=["CPUExecutionProvider"])
    d = ort.InferenceSession(DEC, providers=["CPUExecutionProvider"])
    for name, s in [("encoder", e), ("decoder", d)]:
        print(f"{name} inputs:  {[(i.name, i.shape) for i in s.get_inputs()]}")
        print(f"{name} outputs: {[(o.name, o.shape) for o in s.get_outputs()]}")
    m = Turbo()
    show(np.zeros(SR, np.float32), m.transcribe(np.zeros(SR, np.float32)))
    print("check OK")


def cmd_mic(seconds=5.0):
    import sounddevice as sd
    m = Turbo()
    print("Warming up...")
    m.transcribe(np.zeros(SR, np.float32))
    print(f"Speak Dutch. {seconds:.0f}-second chunks, Ctrl+C to stop.\n")
    try:
        while True:
            a = sd.rec(int(seconds * SR), samplerate=SR, channels=1, dtype="float32")
            sd.wait()
            a = a.flatten()
            if np.sqrt(np.mean(a ** 2)) < 0.003:
                print("(silence, skipped)")
                continue
            show(a, m.transcribe(a))
    except KeyboardInterrupt:
        print("\nStopped.")


def cmd_wav(path):
    import librosa
    a, _ = librosa.load(path, sr=SR, mono=True)
    show(a, Turbo().transcribe(a.astype(np.float32)))


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def cmd_package():
    nm = n_mels()
    fb = mel_filters(nm)
    mel_path = f"{SRC}/mel_filters_{nm}.json"
    json.dump({"n_mels": nm, "n_fft_bins": int(fb.shape[1]), "weights": fb.tolist()}, open(mel_path, "w"))
    files = {"encoder.onnx": ENC, "decoder.onnx": DEC,
             "tokenizer.json": f"{SRC}/tokenizer.json", "mel_filters.json": mel_path}
    manifest = {"format_version": "3", "engine": "whisper", "model_name": NAME,
                "vocab": {"language": LANG, "task": "transcribe"},
                "files": {k: {"sha256": sha256(v), "size": os.path.getsize(v)} for k, v in files.items()}}
    out = f"{NAME}.asrmodel"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, indent=2))
        for dest, src in files.items():
            print(f"  adding {src} -> {dest} ({os.path.getsize(src) / 1e6:.0f} MB)")
            zf.write(src, dest)
    print(f"Created {out} ({os.path.getsize(out) / 1e6:.0f} MB)")


if __name__ == "__main__":
    c = sys.argv[1] if len(sys.argv) > 1 else "check"
    if c == "check":
        cmd_check()
    elif c == "mic":
        cmd_mic()
    elif c == "wav":
        cmd_wav(sys.argv[2])
    elif c == "package":
        cmd_package()
    else:
        sys.exit(__doc__)
