"""Compare SpeechBrain per-utterance WER file with eval_m01.py TSV output.

usage: python compare_sb_vs_onnx.py <speechbrain_wer.txt> <eval_tsv> [n_examples]

Answers: is the WER gap from the model/conversion (hypotheses differ)
or from the references/normalization (same hyps, different scoring)?
"""
import re, sys, unicodedata

def edit_ops(r, h):  # same alignment as eval_m01.py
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

def norm(s):
    s = unicodedata.normalize("NFC", s)
    s = re.sub(r"[^\w' ]+|_", " ", s.lower())
    return re.sub(r"\s+", " ", s).strip()

def parse_sb(path):
    """SpeechBrain wer file -> {utt_id: (ref, hyp)}"""
    out, block = {}, []
    for line in open(path, encoding="utf-8").read().splitlines() + ["===="]:
        if line.startswith("===="):
            if len(block) >= 4 and "%WER" in block[0]:
                uid = block[0].split(",")[0].strip()
                toks = lambda l: " ".join(t.strip() for t in l.split(";") if t.strip() not in ("", "<eps>"))
                out[uid] = (toks(block[1]), toks(block[3]))
            block = []
        else:
            block.append(line)
    return out

def parse_tsv(path):
    rows = {}
    for line in open(path, encoding="utf-8").read().splitlines()[1:]:
        p = line.split("\t")
        if len(p) >= 3:
            rows[p[0]] = (p[1], p[2])
    return rows

def wer(pairs):
    S = D = I = N = 0
    for r, h in pairs:
        r, h = norm(r).split(), norm(h).split()
        s, d, i = edit_ops(r, h)
        S, D, I, N = S + s, D + d, I + i, N + len(r)
    return 100 * (S + D + I) / max(N, 1), S, D, I, N

sb, ours = parse_sb(sys.argv[1]), parse_tsv(sys.argv[2])
nex = int(sys.argv[3]) if len(sys.argv) > 3 else 15
common = sorted(set(sb) & set(ours))
print(f"SpeechBrain utts {len(sb)} | ours {len(ours)} | matched ids {len(common)}")
if not common:
    print("No matching ids. Examples:", list(sb)[:3], list(ours)[:3]); sys.exit()

ref_diff = [u for u in common if norm(sb[u][0]) != norm(ours[u][0])]
print(f"references differ after normalization: {len(ref_diff)} utts")
for u in ref_diff[:5]:
    print(f"  {u}\n    SB : {sb[u][0]}\n    our: {ours[u][0]}")

fmt = lambda t: f"{t[0]:5.1f}%  S/D/I {t[1]}/{t[2]}/{t[3]} of {t[4]}"
print("\nAll scored against YuanYuan's references, same normalization:")
print("  SpeechBrain hyp :", fmt(wer([(sb[u][0], sb[u][1]) for u in common])))
print("  ONNX INT8 hyp   :", fmt(wer([(sb[u][0], ours[u][1]) for u in common])))
print("Ours against our own references:")
print("  ONNX INT8 hyp   :", fmt(wer([(ours[u][0], ours[u][1]) for u in common])))

hyp_diff = [u for u in common if norm(sb[u][1]) != norm(ours[u][1])]
print(f"\nhypotheses differ: {len(hyp_diff)}/{len(common)} utts")
score = lambda r, h: sum(edit_ops(norm(r).split(), norm(h).split()))
worse = sorted(hyp_diff, key=lambda u: score(sb[u][0], ours[u][1]) - score(sb[u][0], sb[u][1]), reverse=True)
for u in worse[:nex]:
    r = sb[u][0]
    print(f"\n{u}  (SB err {score(r, sb[u][1])}, ONNX err {score(r, ours[u][1])})"
          f"\n  ref : {r}\n  SB  : {sb[u][1]}\n  ONNX: {ours[u][1]}")
