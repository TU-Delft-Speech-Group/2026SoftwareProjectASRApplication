"""Memory + speed + output per setting, each in a fresh process (Dutch KV model, 4 threads)."""
import sys, json, subprocess, resource, time
import numpy as np

ENC = "whisper-small-nl-m0102-onnx/encoder_model_int8.onnx"
XKV = "whisper-small-nl-m0102-onnx-kv/cross_kv_int8.onnx"
DEC = "whisper-small-nl-m0102-onnx-kv/decoder_step_int8.onnx"
FORCED = [50258, 50271, 50359, 50363]
# (encoder_lean, others_lean): lean = arena off + memory pattern off
CONFIGS = {"default": (False, False), "all_lean": (True, True), "encoder_lean": (True, False)}

def peak_mb():
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r / 2**20 if sys.platform == "darwin" else r / 2**10

def child(name):
    import onnxruntime as ort
    def o(lean):
        s = ort.SessionOptions(); s.intra_op_num_threads = 4
        if lean: s.enable_cpu_mem_arena = False; s.enable_mem_pattern = False
        return s
    enc_lean, oth_lean = CONFIGS[name]
    p = lambda f, lean: ort.InferenceSession(f, o(lean), providers=["CPUExecutionProvider"])
    enc, xkv, dec = p(ENC, enc_lean), p(XKV, oth_lean), p(DEC, oth_lean)
    load = peak_mb()
    mel = (np.random.default_rng(0).standard_normal((1, 80, 3000)) * 0.3).astype(np.float32)
    enc_t, step_t = [], []
    for _ in range(3):
        t = time.perf_counter(); h = enc.run(None, {enc.get_inputs()[0].name: mel})[0]; enc_t.append(time.perf_counter() - t)
        ck, cv = xkv.run(None, {"encoder_hidden_states": h})
        L, _, H, _, D = ck.shape
        sk = np.zeros((L, 1, H, 1, D), np.float32); sv = sk.copy(); toks = list(FORCED)
        t = time.perf_counter()
        for i in range(40):
            lg, sk, sv = dec.run(None, {"token": np.array([[toks[min(i, len(toks) - 1)]]], np.int64),
                                         "pos": np.array([i], np.int64), "self_k": sk, "self_v": sv,
                                         "cross_k": ck, "cross_v": cv})
            if i >= len(FORCED) - 1: toks.append(int(lg.reshape(-1).argmax()))
        step_t.append((time.perf_counter() - t) / 40)
    print(json.dumps({"load": round(load), "peak": round(peak_mb()), "enc": round(np.median(enc_t) * 1000),
                      "step": round(np.median(step_t) * 1000, 1), "toks": toks}))

if __name__ == "__main__":
    if len(sys.argv) > 1: child(sys.argv[1]); sys.exit()
    res = {}
    for name in CONFIGS:
        out = subprocess.run([sys.executable, __file__, name], capture_output=True, text=True)
        res[name] = json.loads(out.stdout.strip().splitlines()[-1])
    b = res["default"]
    print(f"{'setting':14s} {'load MB':>8s} {'peak MB':>8s} {'enc ms':>7s} {'ms/step':>8s}  same tokens")
    for n, r in res.items():
        print(f"{n:14s} {r['load']:8d} {r['peak']:8d} {r['enc']:7d} {r['step']:8.1f}  {r['toks'] == b['toks']}")
