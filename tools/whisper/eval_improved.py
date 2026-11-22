"""Evaluate Whisper with improved decoding on LibriSpeech test-clean."""
import os, json, numpy as np, librosa, onnxruntime as ort, soundfile as sf, time

LIBRI_DIR = "LibriSpeech/test-clean"

# Collect samples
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
samples = samples[:50]

def load_model(model_dir):
    encoder = ort.InferenceSession(f"{model_dir}/encoder_model.onnx")
    decoder = ort.InferenceSession(f"{model_dir}/decoder_model.onnx")
    with open(f"{model_dir}/vocab.json") as f:
        vocab = json.load(f)
    id_to_token = {v: k for k, v in vocab.items()}
    return encoder, decoder, id_to_token

def compute_mel(audio_path):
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
    return log_mel[np.newaxis, :, :].astype(np.float32)

def transcribe_improved(mel_input, encoder, decoder, id_to_token):
    """Greedy decode with repetition suppression and better stopping."""
    enc_out = encoder.run(None, {"input_features": mel_input})[0]
    tokens = [50258, 50259, 50359, 50363]
    
    # Suppress tokens: noisy special tokens that cause hallucination
    suppress_tokens = set()
    # Suppress language tokens, task tokens, timestamps in generation
    for t in range(50257, 51865):
        if t not in {50257}:  # Allow only EOS
            suppress_tokens.add(t)
    # Also suppress common hallucination tokens
    suppress_blank = {50257}  # Don't suppress EOS
    
    for step in range(224):
        logits = decoder.run(None, {
            "input_ids": np.array([tokens], dtype=np.int64),
            "encoder_hidden_states": enc_out
        })[0]
        
        last_logits = logits[0, -1, :].copy()
        
        # Suppress special tokens (except EOS)
        for t in suppress_tokens:
            last_logits[t] = -float('inf')
        
        # No-repeat 3-gram: prevent repeating any 3-gram
        if len(tokens) >= 3:
            for i in range(len(tokens) - 2):
                trigram = (tokens[i], tokens[i+1], tokens[i+2])
                if len(tokens) >= 3 and tokens[-2] == trigram[0] and tokens[-1] == trigram[1]:
                    last_logits[trigram[2]] = -float('inf')
        
        # Repetition penalty: penalize tokens already seen
        for prev_token in set(tokens[4:]):
            last_logits[prev_token] *= 0.9  # mild penalty
        
        next_token = int(np.argmax(last_logits))
        tokens.append(next_token)
        
        if next_token == 50257:  # EOS
            break
    
    text_tokens = [id_to_token.get(t, "") for t in tokens[4:] if t < 50257]
    return "".join(text_tokens).replace(chr(288), " ").strip().lower()

def wer(ref, hyp):
    r, h = ref.split(), hyp.split()
    d = [[0]*(len(h)+1) for _ in range(len(r)+1)]
    for i in range(len(r)+1): d[i][0] = i
    for j in range(len(h)+1): d[0][j] = j
    for i in range(1, len(r)+1):
        for j in range(1, len(h)+1):
            d[i][j] = d[i-1][j-1] if r[i-1]==h[j-1] else 1+min(d[i-1][j], d[i][j-1], d[i-1][j-1])
    return d[len(r)][len(h)] / max(len(r), 1)

# Run on whisper-tiny first
print("=== whisper-tiny + improved decoding ===\n")
encoder, decoder, id_to_token = load_model("whisper-tiny-onnx")
total_wer, count = 0, 0
for flac, ref in samples:
    mel = compute_mel(flac)
    hyp = transcribe_improved(mel, encoder, decoder, id_to_token)
    w = wer(ref, hyp)
    total_wer += w
    count += 1
    if count <= 10 or w > 0.3:
        print(f"[{count:2d}] WER={w:.2f} | {ref[:60]}")
        if w > 0: print(f"     HYP: {hyp[:60]}")

print(f"\n>>> whisper-tiny improved: {total_wer/count:.3f} ({total_wer/count*100:.1f}%) WER\n")
