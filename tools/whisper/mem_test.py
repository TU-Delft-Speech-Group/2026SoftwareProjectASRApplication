"""Peak memory of the Dutch KV model under different ONNX Runtime settings.
Each setting runs in a fresh process; prints peak RSS after load and after one inference."""
import sys, subprocess, json, resource
import numpy as np

ENC = "whisper-small-nl-m0102-onnx/encoder_model_int8.onnx"
XKV = "whisper-small-nl-m0102-onnx-kv/cross_kv_int8.onnx"
DEC = "whisper-small-nl-m0102-onnx-kv/decoder_step_int8.onnx"

CONFIGS = {
    "default":            {},
    "no_arena":           {"arena": False},
    "no_arena_no_mempat": {"arena": False, "mempat": False},
    "no_prepack":         {"prepack": False},
    "opt_basic":          {"opt": "basic"},
    "all_three":          {"arena": False, "mempat": False, "prepack": False},
}

def peak_mb():
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r / 2**20 if sys.platform == "darwin" else r / 2**10   # bytes on macOS, KB on Linux

def child(cfg):
    import onnxruntime as ort
    o = ort.SessionOptions()
    o.intra_op_num_threads = 4
    if cfg.get("arena") is False:   o.enable_cpu_mem_arena = False
    if cfg.get("mempat") is False:  o.enable_mem_pattern = False
    if cfg.get("prepack") is False: o.add_session_config_entry("session.disable_prepacking", "1")
    if cfg.get("opt") == "basic":   o.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
    base = peak_mb()
    enc = ort.InferenceSession(ENC, o, providers=["CPUExecutionProvider"])
    xkv = ort.InferenceSession(XKV, o, providers=["CPUExecutionProvider"])
    dec = ort.InferenceSession(DEC, o, providers=["CPUExecutionProvider"])
    loaded = peak_mb()
    h = enc.run(None, {enc.get_inputs()[0].name: np.zeros((1, 80, 3000), np.float32)})[0]
    ck, cv = xkv.run(None, {"encoder_hidden_states": h})
    L, _, H, _, D = ck.shape
    sk = np.zeros((L, 1, H, 1, D), np.float32); sv = sk.copy()
    for i, tok in enumerate([50258, 50271, 50359, 50363]):
        _, sk, sv = dec.run(None, {"token": np.array([[tok]], np.int64), "pos": np.array([i], np.int64),
                                   "self_k": sk, "self_v": sv, "cross_k": ck, "cross_v": cv})
    print(json.dumps({"base": round(base), "after_load": round(loaded), "after_run": round(peak_mb())}))

if __name__ == "__main__":
    if len(sys.argv) > 1:
        child(CONFIGS[sys.argv[1]]); sys.exit()
    print(f"{'setting':22s} {'base':>6s} {'load':>6s} {'run':>6s}  (peak RSS, MB)")
    for name in CONFIGS:
        out = subprocess.run([sys.executable, __file__, name], capture_output=True, text=True)
        try:
            r = json.loads(out.stdout.strip().splitlines()[-1])
            print(f"{name:22s} {r['base']:6d} {r['after_load']:6d} {r['after_run']:6d}")
        except Exception:
            print(f"{name:22s} FAILED: {out.stderr.strip().splitlines()[-1] if out.stderr else '?'}")
