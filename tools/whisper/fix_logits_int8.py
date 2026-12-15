"""
Fix the INT8 decoder_step output layer.

Problem: after dedup, the tied embedding / output weight is stored once as int8 [V, d],
but the output layer does DequantizeLinear(full weight) -> Transpose -> FP32 MatMul at
EVERY token (40M values per step).

Fix: store the weight once, pre-transposed as int8 [d, V]:
  - output layer:  DynamicQuantizeLinear(x) -> MatMulInteger(x_q, W_T) -> Cast -> Mul(scale)
  - embedding:     Gather(W_T, token, axis=1) -> DequantizeLinear -> Transpose (tiny vector)
Same file size, no per-token dequantization.

Usage:  python3 fix_logits_int8.py [path]   (default: whisper-small-en-onnx-kv/decoder_step_int8.onnx)
A backup is written next to it as *_before_fix.onnx.
"""
import os, shutil, sys, time
import numpy as np
import onnx
from onnx import helper, numpy_helper, TensorProto


def fix(path):
    m = onnx.load(path)
    g = m.graph
    nodes = list(g.node)
    init = {i.name: i for i in g.initializer}

    wq = [n for n, i in init.items()
          if len(i.dims) == 2 and i.dims[0] > 50000 and i.data_type in (TensorProto.INT8, TensorProto.UINT8)]
    assert len(wq) == 1, f"expected one big int8 [V,d] weight, found {wq}"
    wq = wq[0]

    def users(name):
        return [k for k, n in enumerate(nodes) if name in n.input]

    u = users(wq)
    assert len(u) == 2, f"weight has {len(u)} users, expected 2 (Dequantize + Gather)"
    i_deq = next(k for k in u if nodes[k].op_type == "DequantizeLinear")
    i_gat = next(k for k in u if nodes[k].op_type == "Gather")
    (i_tr,) = users(nodes[i_deq].output[0]); assert nodes[i_tr].op_type == "Transpose"
    (i_mm,) = users(nodes[i_tr].output[0]);  assert nodes[i_mm].op_type == "MatMul"
    (i_gdq,) = users(nodes[i_gat].output[0]); assert nodes[i_gdq].op_type == "DequantizeLinear"

    deq, gat, mm, gdq = nodes[i_deq], nodes[i_gat], nodes[i_mm], nodes[i_gdq]
    w_scale = deq.input[1]
    if len(deq.input) > 2 and deq.input[2]:
        w_zp = deq.input[2]
    else:
        w_zp = "lm_w_zp"
        g.initializer.append(numpy_helper.from_array(np.array(0, np.uint8 if init[wq].data_type == TensorProto.UINT8 else np.int8), w_zp))

    # 1. single pre-transposed int8 weight [d, V]
    W = numpy_helper.to_array(init[wq])
    wt = wq + "_T"
    g.initializer.append(numpy_helper.from_array(np.ascontiguousarray(W.T), wt))

    # 2. output layer -> MatMulInteger
    x, out = mm.input[0], mm.output[0]
    lm = [
        helper.make_node("DynamicQuantizeLinear", [x], ["lm_xq", "lm_xs", "lm_xzp"], name="lm_dql"),
        helper.make_node("MatMulInteger", ["lm_xq", wt, "lm_xzp", w_zp], ["lm_i32"], name="lm_mmi"),
        helper.make_node("Cast", ["lm_i32"], ["lm_f"], to=TensorProto.FLOAT, name="lm_cast"),
        helper.make_node("Mul", ["lm_xs", w_scale], ["lm_s"], name="lm_scale"),
        helper.make_node("Mul", ["lm_f", "lm_s"], [out], name="lm_out"),
    ]

    # 3. embedding -> Gather on axis 1 of W_T, then transpose the small result
    idx_rank = 2
    for vi in list(g.input) + list(g.value_info):
        if vi.name == gat.input[1]:
            idx_rank = len(vi.type.tensor_type.shape.dim)
    emb_out = gdq.output[0]
    gat.input[0] = wt
    del gat.attribute[:]
    gat.attribute.append(helper.make_attribute("axis", 1))
    gat.output[0] = "emb_q_t"
    gdq.input[0] = "emb_q_t"
    gdq.output[0] = "emb_t"
    perm = list(range(1, idx_rank + 1)) + [0]
    emb_tr = helper.make_node("Transpose", ["emb_t"], [emb_out], perm=perm, name="emb_transpose")

    # rebuild node list (topological order preserved)
    new_nodes = []
    for k, n in enumerate(nodes):
        if k in (i_deq, i_tr):
            continue
        if k == i_mm:
            new_nodes.extend(lm); continue
        new_nodes.append(n)
        if k == i_gdq:
            new_nodes.append(emb_tr)
    del g.node[:]
    g.node.extend(new_nodes)

    keep = [i for i in g.initializer if i.name != wq]
    del g.initializer[:]
    g.initializer.extend(keep)

    # drop stale shape info for renamed tensors
    keep_vi = [v for v in g.value_info if v.name not in (emb_out, out)]
    del g.value_info[:]
    g.value_info.extend(keep_vi)

    onnx.save(m, path)


def check(fixed, before, cross_path):
    import onnxruntime as ort
    rng = np.random.default_rng(0)
    co = ort.InferenceSession(cross_path)
    ck, cv = co.run(None, {"encoder_hidden_states": rng.standard_normal((1, 1500, co.get_inputs()[0].shape[2])).astype(np.float32)})
    L, _, H, _, Dh = ck.shape
    toks = [50258, 50259, 50359, 50363, 440, 2068, 7981, 1308, 13, 286] + [291] * 20
    res = {}
    for tag, p in [("before", before), ("fixed", fixed)]:
        s = ort.InferenceSession(p)
        sk = np.zeros((L, 1, H, 1, Dh), np.float32); sv = sk.copy()
        logits, t0 = [], time.time()
        for i, t in enumerate(toks):
            lg, sk, sv = s.run(None, {"token": np.array([[t]], np.int64), "pos": np.array([i], np.int64),
                                      "self_k": sk, "self_v": sv, "cross_k": ck, "cross_v": cv})
            logits.append(lg[0])
        res[tag] = (np.array(logits), (time.time() - t0) / len(toks) * 1000)
    a, b = res["before"][0], res["fixed"][0]
    agree = int((a.argmax(1) == b.argmax(1)).sum())
    corr = np.mean([np.corrcoef(a[i], b[i])[0, 1] for i in range(len(a))])
    print(f"  argmax agreement before/fixed: {agree}/{len(toks)}   mean logit correlation: {corr:.5f}")
    print(f"  ms per decoder step: before {res['before'][1]:.1f}  ->  fixed {res['fixed'][1]:.1f}")


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else "whisper-small-en-onnx-kv/decoder_step_int8.onnx"
    backup = path.replace(".onnx", "_before_fix.onnx")
    if not os.path.exists(backup):
        shutil.copy(path, backup)
    else:
        shutil.copy(backup, path)          # re-running starts again from the original
    fix(path)
    print(f"fixed {path}: {os.path.getsize(path)/1e6:.0f} MB (backup: {backup})")
    check(path, backup, os.path.join(os.path.dirname(path), "cross_kv_int8.onnx"))
