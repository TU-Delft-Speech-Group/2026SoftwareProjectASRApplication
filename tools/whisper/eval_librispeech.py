"""Evaluate Whisper-tiny on LibriSpeech test-clean."""
import os, json, numpy as np, librosa, onnxruntime as ort, soundfile as sf
from urllib.request import urlretrieve
import tarfile

# Download LibriSpeech test-clean-small if not present
LIBRI_TAR = "test-clean-small.tar.gz"
LIBRI_DIR = "LibriSpeech/test-clean"

if not os.path.exists(LIBRI_DIR):
    url = "https://www.openslr.org/resources/12/test-clean.tar.gz"
    print(f"Downloading LibriSpeech test-clean ({url})...")
    print("This is ~350MB, will take a few minutes...")
    urlretrieve(url, LIBRI_TAR)
    print("Extracting...")
    with tarfile.open(LIBRI_TAR) as tar:
        tar.extractall()
    print("Done!")

# Collect audio files and transcripts
samples = []
for root, dirs, files in os.walk(LIBRI_DIR):
    for f in files:
        if f.endswith('.trans.txt'):
            with open(os.path.join(root, f)) as tf:
                for line in tf:
                    parts = line.strip().split(' ', 1)
                    uid, text = parts[0], parts[1]
                    flac = os.path.join(root, uid + '.flac')
                    if os.path.exists(flac):
                        samples.append((flac, text.lower()))

print(f"Found {len(samples)} samples")
samples = samples[:50]  # First 50 for quick eval

# Load Whisper
model_dir = "whisper-tiny-onnx"
encoder = ort.InferenceSession(f"{model_dir}/encoder_model.onnx")
decoder = ort.InferenceSession(f"{model_dir}/decoder_model.onnx")
with open(f"{model_dir}/vocab.json") as f:
    vocab = json.load(f)
id_to_token = {v: k for k, v in vocab.items()}

def transcribe(audio_path):
    audio, sr = sf.read(audio_path)
    if sr != 16000:
        audio = librosa.resample(audio.astype(np.float32), orig_sr=sr, target_sr=16000)
    audio = audio.astype(np.float32)
    
    mel = librosa.feature.melspectrogram(y=audio, sr=16000, n_fft=400, hop_length=160, n_mels=80)
    log_mel = np.log10(np.clip(mel, 1e-10, None))
    log_mel = np.maximum(log_mel, log_mel.max() - 8.0)
    log_mel = (log_mel + 4.0) / 4.0
    if log_mel.shape[1] < 3000:
        log_mel = np.pad(log_mel, ((0,0),(0, 3000 - log_mel.shape[1])))
    else:
        log_mel = log_mel[:, :3000]
    mel_input = log_mel[np.newaxis, :, :].astype(np.float32)
    
    enc_out = encoder.run(None, {"input_features": mel_input})[0]
    tokens = [50258, 50259, 50359, 50363]
    for _ in range(224):
        logits = decoder.run(None, {"input_ids": np.array([tokens], dtype=np.int64), "encoder_hidden_states": enc_out})[0]
        t = int(np.argmax(logits[0, -1, :]))
        tokens.append(t)
        if t == 50257: break
    return "".join([id_to_token.get(t, "") for t in tokens[4:] if t < 50257]).replace(chr(288), " ").strip().lower()

def wer(ref, hyp):
    r, h = ref.split(), hyp.split()
    d = [[0]*(len(h)+1) for _ in range(len(r)+1)]
    for i in range(len(r)+1): d[i][0] = i
    for j in range(len(h)+1): d[0][j] = j
    for i in range(1, len(r)+1):
        for j in range(1, len(h)+1):
            d[i][j] = d[i-1][j-1] if r[i-1]==h[j-1] else 1+min(d[i-1][j], d[i][j-1], d[i-1][j-1])
    return d[len(r)][len(h)] / max(len(r), 1)

print(f"\n=== Whisper-tiny on LibriSpeech test-clean ({len(samples)} samples) ===\n")
total_wer, count = 0, 0
for flac, ref in samples:
    hyp = transcribe(flac)
    w = wer(ref, hyp)
    total_wer += w
    count += 1
    status = "OK" if w == 0 else f"WER={w:.2f}"
    print(f"[{count:2d}] {status} | {ref[:70]}")
    if w > 0:
        print(f"     HYP: {hyp[:70]}")

avg = total_wer / count
perfect = sum(1 for _, ref in zip(range(count), samples) if wer(ref[1], transcribe(ref[0])) == 0)
print(f"\n=== Results ===")
print(f"Samples: {count}")
print(f"Average WER: {avg:.3f} ({avg*100:.1f}%)")
