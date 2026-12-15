"""
Export a KV-cache decoder for the fine-tuned whisper-small (HF format).

Produces in whisper-small-en-onnx-kv/:
  cross_kv.onnx          encoder_hidden_states [1,1500,d] -> cross_k, cross_v [L,1,H,1500,Dh]  (once per clip)
  decoder_step.onnx      one token + self-attn cache -> logits [1,V], new cache                 (once per token)
  cross_kv_int8.onnx, decoder_step_int8.onnx   (MatMul+Gather INT8, app-compatible, no ConvInteger)

Cache design: slot 0 of the self-attention cache is a masked dummy, so the cache
length is always >= 1 (start with zeros of shape [L,1,H,1,Dh]). Real token i
lives in slot i+1 and uses position embedding i.
"""
import argparse, json, math, os, shutil
import numpy as np, torch, onnx, onnxruntime as ort
from transformers import WhisperForConditionalGeneration
from onnxruntime.quantization import quantize_dynamic, QuantType

ap = argparse.ArgumentParser()
ap.add_argument("--hf", default="whisper-small-en-hf", help="HF model folder (from sb_to_hf.py)")
ap.add_argument("--out", default="whisper-small-en-onnx-kv")
ap.add_argument("--tokenizer", default=None, help="tokenizer.json (default: <hf>/tokenizer.json)")
ap.add_argument("--lang", default="en")
args = ap.parse_args()
HF_DIR, OUT = args.hf, args.out
TOKENIZER = args.tokenizer or os.path.join(HF_DIR, "tokenizer.json")
_added = {t["content"]: t["id"] for t in json.load(open(TOKENIZER, encoding="utf-8"))["added_tokens"]}
FORCED = [_added[t] for t in ["<|startoftranscript|>", f"<|{args.lang}|>", "<|transcribe|>", "<|notimestamps|>"]]
print(f"forced tokens ({args.lang}): {FORCED}")
os.makedirs(OUT, exist_ok=True)

model = WhisperForConditionalGeneration.from_pretrained(HF_DIR).eval()
cfg = model.config
dec = model.model.decoder
L, d, H = cfg.decoder_layers, cfg.d_model, cfg.decoder_attention_heads
Dh = d // H
SCALE = Dh ** -0.5
EMB_SCALE = math.sqrt(d) if getattr(cfg, "scale_embedding", False) else 1.0
print(f"decoder: {L} layers, d={d}, heads={H}, vocab={cfg.vocab_size}")


def heads(x):   # [1,T,d] -> [1,H,T,Dh]
    return x.view(1, -1, H, Dh).transpose(1, 2)


def merge(x):   # [1,H,T,Dh] -> [1,T,d]
    return x.transpose(1, 2).reshape(1, -1, d)


class CrossKV(torch.nn.Module):
    def __init__(self):
        super().__init__()
        self.dec = dec

    def forward(self, encoder_hidden_states):
        ks, vs = [], []
        for layer in self.dec.layers:
            ks.append(heads(layer.encoder_attn.k_proj(encoder_hidden_states)))
            vs.append(heads(layer.encoder_attn.v_proj(encoder_hidden_states)))
        return torch.stack(ks), torch.stack(vs)


class Step(torch.nn.Module):
    def __init__(self):
        super().__init__()
        self.dec = dec
        self.proj_out = model.proj_out

    def forward(self, token, pos, self_k, self_v, cross_k, cross_v):
        x = self.dec.embed_tokens(token) * EMB_SCALE + self.dec.embed_positions.weight[pos].unsqueeze(0)
        T = self_k.shape[3] + 1
        bias = (torch.arange(T) == 0).to(x.dtype) * -1e9      # mask dummy slot 0
        new_k, new_v = [], []
        for i, layer in enumerate(self.dec.layers):
            h = layer.self_attn_layer_norm(x)
            q = heads(layer.self_attn.q_proj(h))
            K = torch.cat([self_k[i], heads(layer.self_attn.k_proj(h))], dim=2)
            V = torch.cat([self_v[i], heads(layer.self_attn.v_proj(h))], dim=2)
            new_k.append(K); new_v.append(V)
            a = torch.softmax(q @ K.transpose(-1, -2) * SCALE + bias, dim=-1) @ V
            x = x + layer.self_attn.out_proj(merge(a))

            h = layer.encoder_attn_layer_norm(x)
            q = heads(layer.encoder_attn.q_proj(h))
            a = torch.softmax(q @ cross_k[i].transpose(-1, -2) * SCALE, dim=-1) @ cross_v[i]
            x = x + layer.encoder_attn.out_proj(merge(a))

            h = layer.final_layer_norm(x)
            x = x + layer.fc2(layer.activation_fn(layer.fc1(h)))
        logits = self.proj_out(self.dec.layer_norm(x))[:, 0]
        return logits, torch.stack(new_k), torch.stack(new_v)


cross, step = CrossKV().eval(), Step().eval()

# ---------------------------------------------------------------- 1. PyTorch check vs HF full decoder
print("\n[1] checking step decoder against HF full decoder...")
torch.manual_seed(0)
toks = FORCED + [440, 2068, 7981, 1308, 13, 286]
with torch.no_grad():
    enc = torch.randn(1, 1500, d)
    ref = model(encoder_outputs=(enc,), decoder_input_ids=torch.tensor([toks]), use_cache=False).logits[0]
    ck, cv = cross(enc)
    sk = torch.zeros(L, 1, H, 1, Dh); sv = torch.zeros(L, 1, H, 1, Dh)
    diffs = []
    for i, t in enumerate(toks):
        lg, sk, sv = step(torch.tensor([[t]]), torch.tensor([i]), sk, sv, ck, cv)
        diffs.append((lg[0] - ref[i]).abs().max().item())
print(f"    max |logit diff| per position: {max(diffs):.2e}  (should be < 1e-3)")
assert max(diffs) < 1e-2, "step decoder does not match HF decoder"


# ---------------------------------------------------------------- 2. export
def export(module, args, path, names_in, names_out, dyn):
    prog = torch.onnx.export(module, args, dynamo=True, input_names=names_in,
                             output_names=names_out, dynamic_shapes=dyn)
    try:
        prog.save(path, external_data=False)
    except TypeError:
        prog.save(path)
        try:
            onnx.save(onnx.load(path), path)
        except ValueError:
            pass  # over 2 GB: keep the separate weights file
    m = onnx.load(path, load_external_data=False)
    if any(t.data_location == onnx.TensorProto.EXTERNAL for t in m.graph.initializer):
        print(f"    {path}: over 2 GB, weights kept in {os.path.basename(path)}.data")
    else:
        for f in os.listdir(OUT):
            if f.endswith(".data"):
                os.remove(os.path.join(OUT, f))
    print(f"    {path}: {os.path.getsize(path)/1e6:.0f} MB")


print("\n[2] exporting...")
P = torch.export.Dim("past", min=1, max=512)
with torch.no_grad():
    export(cross, (enc,), f"{OUT}/cross_kv.onnx",
           ["encoder_hidden_states"], ["cross_k", "cross_v"], None)
    ex_sk = torch.zeros(L, 1, H, 5, Dh)
    export(step, (torch.tensor([[440]]), torch.tensor([4]), ex_sk, ex_sk.clone(), ck, cv),
           f"{OUT}/decoder_step.onnx",
           ["token", "pos", "self_k", "self_v", "cross_k", "cross_v"],
           ["logits", "new_self_k", "new_self_v"],
           {"token": None, "pos": None, "self_k": {3: P}, "self_v": {3: P},
            "cross_k": None, "cross_v": None})

# ---------------------------------------------------------------- 3. ORT check (FP32)
def ort_check(sfx):
    co = ort.InferenceSession(f"{OUT}/cross_kv{sfx}.onnx")
    so = ort.InferenceSession(f"{OUT}/decoder_step{sfx}.onnx")
    k, v = co.run(None, {"encoder_hidden_states": enc.numpy()})
    sk = np.zeros((L, 1, H, 1, Dh), np.float32); sv = sk.copy()
    diffs, agree = [], 0
    for i, t in enumerate(toks):
        lg, sk, sv = so.run(None, {"token": np.array([[t]], np.int64), "pos": np.array([i], np.int64),
                                   "self_k": sk, "self_v": sv, "cross_k": k, "cross_v": v})
        diffs.append(np.abs(lg[0] - ref[i].numpy()).max())
        agree += int(np.argmax(lg[0]) == int(ref[i].argmax()))
    return max(diffs), agree


print("\n[3] ONNX Runtime check (FP32)...")
m, a = ort_check("")
print(f"    max |logit diff|: {m:.2e}, argmax agreement {a}/{len(toks)}")

# ---------------------------------------------------------------- 4. INT8
print("\n[4] INT8 (MatMul + Gather, weights only)...")
for name in ["cross_kv", "decoder_step"]:
    src, dst = f"{OUT}/{name}.onnx", f"{OUT}/{name}_int8.onnx"
    quantize_dynamic(src, dst, weight_type=QuantType.QInt8, op_types_to_quantize=["MatMul", "Gather"],
                     extra_options={"MatMulConstBOnly": True})
    ops = sorted({n.op_type for n in onnx.load(dst, load_external_data=False).graph.node if "Integer" in n.op_type})
    print(f"    {name}: {os.path.getsize(src)/1e6:.0f} MB -> {os.path.getsize(dst)/1e6:.0f} MB, int ops {ops}")
m, a = ort_check("_int8")
print(f"    INT8 argmax agreement vs HF: {a}/{len(toks)} (random inputs, small drift is normal)")

shutil.copy(TOKENIZER, f"{OUT}/tokenizer.json")
print(f"\nDone. Files in {OUT}/")

# ---------------------------------------------------------------- 5. fast int8 output layer
from fix_logits_int8 import fix
_p = f"{OUT}/decoder_step_int8.onnx"
shutil.copy(_p, _p.replace(".onnx", "_before_fix.onnx"))
try:
    fix(_p)
    print("applied fix_logits_int8: shared pre-transposed int8 weight + MatMulInteger output layer")
    m, a = ort_check("_int8")
    print(f"    after fix: INT8 argmax agreement vs HF {a}/{len(toks)}")
except AssertionError as e:
    shutil.copy(_p.replace(".onnx", "_before_fix.onnx"), _p)
    print(f"fix_logits_int8 skipped ({e}); decoder_step_int8 still works, just a slower output layer")
print(f"sizes: " + ", ".join(f"{f} {os.path.getsize(os.path.join(OUT, f))/1e6:.0f} MB"
                             for f in sorted(os.listdir(OUT)) if f.endswith("_int8.onnx")))
