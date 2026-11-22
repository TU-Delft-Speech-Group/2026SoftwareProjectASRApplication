"""Compare streaming vs non-streaming Whisper transcription."""
import os, json, time, numpy as np, librosa, onnxruntime as ort, soundfile as sf

LIBRI_DIR = "LibriSpeech/test-clean"

# Collect 10 samples
samples = []
for root, dirs, files in os.walk(LIBRI_DIR):
    for f in files:
        if f.endswith('.trans.txt'):
            with open(os.path.join(root, f)) as tf:
                for line in tf:
                    parts = line.strip().split(' ', 1)
                    flac = os.path.join(root, parts[0] + '.flac')
                    if os.path.exists(flac):
                        samples.append((flac, parts[1].lower()))
samples = samples[:10]

# Load model
model_dir = "whisper-base-onnx/onnx"
encoder = ort.InferenceSession(f"{model_dir}/encoder_model.onnx")
decoder = ort.InferenceSession(f"{model_dir}/decoder_model.onnx")
with open(f"{model_dir}/../vocab.json") as f:
    vocab = json.load(f)
id_to_token = {v: k for k, v in vocab.items()}

import re
def normalize(text):
    return re.sub(r'[^a-z0-9 ]', '', text.lower().strip()).strip()
def normalize_whisper(text):
    text = re.sub(r'\[.*?\]|\(.*?\)', '', text)
    return re.sub(r'[^a-z0-9 ]', '', text.lower().strip()).strip()

def compute_mel(audio):
    mel = librosa.feature.melspectrogram(y=audio, sr=16000, n_fft=400, hop_length=160, n_mels=80)
    log_mel = np.log10(np.clip(mel, 1e-10, None))
    log_mel = np.maximum(log_mel, log_mel.max() - 8.0)
    log_mel = (log_mel + 4.0) / 4.0
    if log_mel.shape[1] < 3000:
        log_mel = np.pad(log_mel, ((0,0),(0, 3000 - log_mel.shape[1])))
    else:
        log_mel = log_mel[:, :3000]
    return log_mel[np.newaxis, :, :].astype(np.float32)

def greedy_decode(mel_input):
    enc_out = encoder.run(None, {"input_features": mel_input})[0]
    tokens = [50258, 50259, 50359, 50363]
    for _ in range(224):
        logits = decoder.run(None, {"input_ids": np.array([tokens], dtype=np.int64), "encoder_hidden_states": enc_out})[0]
        last = logits[0, -1, :].copy()
        for t in range(50258, 51865): last[t] = -float('inf')
        if len(tokens) >= 3:
            for i in range(len(tokens) - 2):
                if tokens[-2] == tokens[i] and tokens[-1] == tokens[i+1]:
                    last[tokens[i+2]] = -float('inf')
        t = int(np.argmax(last))
        tokens.append(t)
        if t == 50257: break
    return "".join([id_to_token.get(t, "") for t in tokens[4:] if t < 50257]).replace(chr(288), " ").strip()

def wer(ref, hyp):
    r, h = ref.split(), hyp.split()
    if len(r) == 0: return 0 if len(h) == 0 else 1
    d = [[0]*(len(h)+1) for _ in range(len(r)+1)]
    for i in range(len(r)+1): d[i][0] = i
    for j in range(len(h)+1): d[0][j] = j
    for i in range(1, len(r)+1):
        for j in range(1, len(h)+1):
            d[i][j] = d[i-1][j-1] if r[i-1]==h[j-1] else 1+min(d[i-1][j], d[i][j-1], d[i-1][j-1])
    return d[len(r)][len(h)] / len(r)

print("=" * 70)
print("STREAMING vs NON-STREAMING COMPARISON (whisper-tiny, 10 samples)")
print("=" * 70)

non_stream_wer_total = 0
stream_wer_total = 0
count = 0

for flac, ref in samples:
    audio, sr = sf.read(flac)
    if sr != 16000:
        audio = librosa.resample(audio.astype(np.float32), orig_sr=sr, target_sr=16000)
    audio = audio.astype(np.float32)
    duration = len(audio) / 16000
    ref_norm = normalize(ref)

    # --- NON-STREAMING: entire audio at once ---
    t0 = time.time()
    mel = compute_mel(audio)
    hyp_full = greedy_decode(mel)
    time_full = time.time() - t0
    hyp_full_norm = normalize_whisper(hyp_full)
    wer_full = wer(ref_norm, hyp_full_norm)

    # --- STREAMING: simulate 1-second chunks, process growing buffer ---
    chunk_size = 16000  # 1 second chunks
    buffer = np.array([], dtype=np.float32)
    hyp_stream = ""
    t0 = time.time()
    max_buffer = 10 * 16000  # 10 second max like the app
    
    for start in range(0, len(audio), chunk_size):
        chunk = audio[start:start + chunk_size]
        buffer = np.concatenate([buffer, chunk])
        
        # Cap at 10 seconds like the app does
        if len(buffer) > max_buffer:
            buffer = buffer[-max_buffer:]
        
        # Only run inference if >= 1 second
        if len(buffer) >= 16000:
            mel = compute_mel(buffer)
            hyp_stream = greedy_decode(mel)
    
    time_stream = time.time() - t0
    hyp_stream_norm = normalize_whisper(hyp_stream)
    wer_stream = wer(ref_norm, hyp_stream_norm)
    
    non_stream_wer_total += wer_full
    stream_wer_total += wer_stream
    count += 1

    print(f"\n[{count}] Duration: {duration:.1f}s")
    print(f"  REF:        {ref_norm[:70]}")
    print(f"  NON-STREAM: {hyp_full_norm[:70]}")
    print(f"  STREAMING:  {hyp_stream_norm[:70]}")
    print(f"  WER  non-stream: {wer_full:.2f}  |  stream: {wer_stream:.2f}")
    print(f"  TIME non-stream: {time_full:.1f}s  |  stream: {time_stream:.1f}s")

print(f"\n{'=' * 70}")
print(f"RESULTS (10 samples)")
print(f"  Non-streaming avg WER: {non_stream_wer_total/count:.3f} ({non_stream_wer_total/count*100:.1f}%)")
print(f"  Streaming avg WER:     {stream_wer_total/count:.3f} ({stream_wer_total/count*100:.1f}%)")
print(f"{'=' * 70}")
