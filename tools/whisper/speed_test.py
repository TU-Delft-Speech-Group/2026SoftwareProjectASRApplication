"""Speed and output check: default vs memory-saving ONNX Runtime settings (Dutch KV model)."""
import time, numpy as np, onnxruntime as ort

ENC = "whisper-small-nl-m0102-onnx/encoder_model_int8.onnx"
XKV = "whisper-small-nl-m0102-onnx-kv/cross_kv_int8.onnx"
DEC = "whisper-small-nl-m0102-onnx-kv/decoder_step_int8.onnx"
FORCED = [50258, 50271, 50359, 50363]

def opts(arena=True, mempat=True, prepack=True):
    o = ort.SessionOptions(); o.intra_op_num_threads = 4
    o.enable_cpu_mem_arena = arena; o.enable_mem_pattern = mempat
    if not prepack: o.add_session_config_entry("session.disable_prepacking", "1")
    return o

def run(o, mel, steps=40, reps=3):
    s = [ort.InferenceSession(f, o, providers=["CPUExecutionProvider"]) for f in (ENC, XKV, DEC)]
    enc_t, step_t = [], []
    for _ in range(reps):
        t = time.perf_counter(); h = s[0].run(None, {s[0].get_inputs()[0].name: mel})[0]; enc_t.append(time.perf_counter() - t)
        ck, cv = s[1].run(None, {"encoder_hidden_states": h})
        L, _, H, _, D = ck.shape
        sk = np.zeros((L, 1, H, 1, D), np.float32); sv = sk.copy()
        toks, logits_all = list(FORCED), []
        t = time.perf_counter()
        for i in range(steps):
            lg, sk, sv = s[2].run(None, {"token": np.array([[toks[i] if i < len(toks) else toks[-1]]], np.int64),
                                          "pos": np.array([i], np.int64), "self_k": sk, "self_v": sv,
                                          "cross_k": ck, "cross_v": cv})
            if i >= len(FORCED) - 1: toks.append(int(lg.reshape(-1).argmax()))
            logits_all.append(lg.reshape(-1))
        step_t.append((time.perf_counter() - t) / steps)
    return np.median(enc_t) * 1000, np.median(step_t) * 1000, toks, np.stack(logits_all)

rng = np.random.default_rng(0)
mel = (rng.standard_normal((1, 80, 3000)) * 0.3).astype(np.float32)   # fixed pseudo-input, same for all
base = run(opts(), mel)
print(f"{"setting":20s} {'encoder ms':>10s} {'ms/step':>8s}  same tokens  max logit diff")
for name, o in [("default", opts()), ("no_arena", opts(arena=False)), ("no_arena_no_mempat", opts(False, False))]:
    e, st, toks, lg = run(o, mel)
    print(f"{name:20s} {e:10.0f} {st:8.1f}  {str(toks == base[2]):11s}  {np.abs(lg - base[3]).max():.2e}")
