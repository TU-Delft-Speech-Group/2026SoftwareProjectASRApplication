"""
App-faithful streaming simulation: WER and caption latency on dysarthric speech.

Reproduces the app's live captioning logic offline, so the timing settings
(step, cap) can be chosen from measurements instead of guesses:

  RecordingCoordinator           tick every 0.5 s; a tick is skipped while a decode runs
  WhisperTranscriptionService    decode the current segment once >= 1.0 s audio and
                                 >= 1.0 s new audio since the last decode;
                                 local agreement over the last two hypotheses;
                                 cap commit: when a segment is longer than the cap,
                                 cut at the quietest 20 ms window in the last 1.5 s,
                                 decode [start, cut] once more and commit it

Test utterances are concatenated into continuous streams (default about 60 s,
0.3 s silence between utterances), so the cap commit is exercised like in a
long conversation. The decode time on the device is simulated with a timing
profile (default: OnePlus Nord CE4, fused KV build), so the latency numbers
include waiting for the phone.

Metrics
  WER/CER          final text of each stream vs the joined references
                   "flush": the remaining audio is decoded once when listening stops
                   "no flush": the last hypothesis on screen is kept (app stop is
                   blocked by the 1 s step rule when little new audio arrived)
  first-display    for every 0.1 s of audio: time until a caption covering it
  latency          is on screen (decode end - audio position); mean and p90
  update interval  time between caption updates

Not modelled (documented limits): the recorder's VAD gating (waiting for
speech) and the 5 s pause commit; utterance audio already starts with speech.

Usage (experiments folder, venv active):
    python3 stream_sim.py --limit 40                         # smoke test
    python3 stream_sim.py --caps 10 8 6                      # cap sweep
    python3 stream_sim.py --caps 10 --profile ideal          # algorithm only, no device delay
    python3 stream_sim.py --selftest                         # logic check without models

Per-stream hypotheses go to <data>/results/ (confidential, keep out of git);
only aggregate numbers are printed and saved in results/.
"""
import argparse, json, re, sys, time
from pathlib import Path

import numpy as np

SR = 16000
TICK_S = 0.5            # RecordingCoordinator.defaultChunkInterval
CUT_SEARCH_S = 1.5      # WhisperTranscriptionService.cutSearchSeconds
GAP_S = 0.3             # silence between concatenated utterances

# Device timing profiles (ms). nord_ce4_fused: medians from the 2026-11-16
# bug report of the fused build (10 windows): encoder 1829, cross_kv ~140,
# 63.5 ms per decoder step, mel ~12 ms per second of audio.
PROFILES = {
    "nord_ce4_fused": dict(enc=1829, cross=140, tok=63.5, mel_per_s=12.0),
    "ideal":          dict(enc=0, cross=0, tok=0, mel_per_s=0),
}


# --------------------------------------------------------------------------
# Logic copied from the app (keep in sync with whisper_transcription_service.dart)
# --------------------------------------------------------------------------
_key_re = re.compile(r"[^\w]", re.UNICODE)


def _key(w):
    return _key_re.sub("", w.lower()).replace("_", "")


def common_prefix(a, b):
    n, i = min(len(a), len(b)), 0
    while i < n and _key(a[i]) == _key(b[i]):
        i += 1
    return i


def quietest_point(pcm, frm, to):
    """Centre of the lowest-energy 20 ms window (hop 10 ms) in [frm, to)."""
    win, hop = 320, 160
    if to - frm < win:
        return to
    c = np.concatenate([[0.0], np.cumsum(pcm[frm:to].astype(np.float64) ** 2)])
    starts = np.arange(0, to - frm - win + 1, hop)
    e = c[starts + win] - c[starts]
    return frm + int(starts[int(np.argmin(e))]) + win // 2


def simulate_stream(pcm, decode, cap_s, step_s, min_s, profile, n_forced, agreement=True):
    """Runs the app logic over one stream. decode(audio) -> (text, n_generated)."""
    p = PROFILES[profile] if isinstance(profile, str) else profile
    end = len(pcm)
    min_n, step_n, cap_n = int(min_s * SR), int(step_s * SR), int(cap_s * SR)

    seg_start = last_end = 0
    prev, confirmed = [], []
    committed, last_hyp = [], ""
    busy_until = 0.0
    events = []           # (time on screen, audio end covered)
    n_dec = 0
    revisions = 0      # words on screen changed or removed by the next update
    prev_disp = []
    compute_s = 0.0

    def run(audio):
        nonlocal n_dec, compute_s
        text, ngen = decode(audio)
        c = (p["mel_per_s"] * len(audio) / SR + p["enc"] + p["cross"]
             + (n_forced + ngen) * p["tok"]) / 1000.0
        n_dec += 1
        compute_s += c
        return text, c

    t = TICK_S
    while t * SR <= end + 1e-9:
        total = min(int(round(t * SR)), end)
        if t >= busy_until and total - seg_start >= min_n and total - last_end >= step_n:
            if total - seg_start > cap_n:
                cap_end = seg_start + cap_n
                cut = quietest_point(pcm, max(seg_start + min_n, cap_end - int(CUT_SEARCH_S * SR)), cap_end)
                text, c = run(pcm[seg_start:cut])
                busy_until = t + c
                committed.append(text)
                events.append((busy_until, cut))
                seg_start = last_end = cut
                prev, confirmed, last_hyp = [], [], ""
                prev_disp = []
            else:
                text, c = run(pcm[seg_start:total])
                busy_until = t + c
                last_end = total
                words = text.split()
                if agreement:
                    agreed = common_prefix(prev, words)
                    if agreed > len(confirmed) and common_prefix(confirmed, words) == len(confirmed):
                        confirmed = words[:agreed]
                    prev = words
                    shown = confirmed + words[len(confirmed):]
                else:
                    shown = words
                if words:   # the app ignores empty decodes on screen
                    revisions += max(0, len(prev_disp) - common_prefix(prev_disp, shown))
                    prev_disp = shown
                last_hyp = " ".join(shown)
                events.append((busy_until, total))
        t += TICK_S

    # Listening stops at the end of the stream.
    stop_t = max(end / SR, busy_until)
    rest = pcm[seg_start:end]
    flush_text = ""
    if len(rest) >= int(0.3 * SR):
        flush_text, c = run(rest)
        events.append((stop_t + c, end))
    final_flush = " ".join(x for x in committed + [flush_text] if x)
    final_noflush = " ".join(x for x in committed + [last_hyp] if x)

    # First-display latency per 0.1 s of audio.
    events.sort()
    lat = []
    for pos in np.arange(0.05, end / SR, 0.1):
        need = int(pos * SR)
        shown = next((et for et, aend in events if aend >= need), None)
        if shown is not None:
            lat.append(shown - pos)
    times = [et for et, _ in events]
    gaps = np.diff(times) if len(times) > 1 else np.array([])
    return dict(final_flush=final_flush, final_noflush=final_noflush, latency=lat,
                gaps=gaps.tolist(), n_dec=n_dec, revisions=revisions, compute_s=compute_s, audio_s=end / SR)


def build_streams(items, read_audio, stream_s):
    """Concatenates utterances (in test-set order) into ~stream_s second streams."""
    streams, cur, refs, ids = [], [], [], []
    gap = np.zeros(int(GAP_S * SR), np.float32)
    for uid, path, ref in items:
        a = read_audio(path)
        cur += [a, gap]; refs.append(ref); ids.append(uid)
        if sum(len(x) for x in cur) >= stream_s * SR:
            streams.append((ids, np.concatenate(cur), " ".join(refs)))
            cur, refs, ids = [], [], []
    if cur:
        streams.append((ids, np.concatenate(cur), " ".join(refs)))
    return streams


# --------------------------------------------------------------------------
# Self-test of the logic with a fake decoder (no models needed)
# --------------------------------------------------------------------------
def selftest():
    rng = np.random.default_rng(0)
    # 25 s "speech": loud noise with a quiet 0.2 s gap every 2 s; one word per 0.5 s
    pcm = (rng.standard_normal(25 * SR) * 0.3).astype(np.float32)
    for g in range(2, 25, 2):
        pcm[g * SR: g * SR + int(0.2 * SR)] *= 0.001
    words = [f"w{i}" for i in range(50)]
    offsets = {}

    def decode(audio):
        # identify where this audio starts by matching samples (fake "recognition")
        key = audio[:64].tobytes()
        if key not in offsets:
            idx = next(i for i in range(0, len(pcm) - 64) if pcm[i:i + 64].tobytes() == key)
            offsets[key] = idx
        s = offsets[key]
        a, b = s / SR, (s + len(audio)) / SR
        out = [w for i, w in enumerate(words) if a <= i * 0.5 + 0.25 < b]
        return " ".join(out), len(out) + 1

    r = simulate_stream(pcm, decode, cap_s=10, step_s=1.0, min_s=1.0, profile="ideal", n_forced=4)
    got = r["final_flush"].split()
    assert got == words, f"flush text wrong: {got[:10]}..."
    assert max(r["latency"]) <= 1.5 + 1e-6, f"ideal latency too high: {max(r['latency'])}"
    r2 = simulate_stream(pcm, decode, cap_s=10, step_s=1.0, min_s=1.0, profile="nord_ce4_fused", n_forced=4)
    assert r2["final_flush"].split() == words, "flush text wrong with device timing"
    assert np.mean(r2["latency"]) > np.mean(r["latency"]), "device timing should add latency"
    print(f"selftest OK: {len(got)} words recovered across cap commits; "
          f"ideal latency mean {np.mean(r['latency']):.2f} s, device mean {np.mean(r2['latency']):.2f} s, "
          f"{r2['n_dec']} decodes")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=str(Path.home() / "disc-data"))
    ap.add_argument("--set", default="dysone-nl")
    ap.add_argument("--lang", default="nl")
    ap.add_argument("--model", default="small-nl-m0102-int8-kv")
    ap.add_argument("--caps", nargs="+", type=float, default=[10.0])
    ap.add_argument("--step", type=float, default=1.0, help="min. new audio between decodes (app: 1.0 s)")
    ap.add_argument("--min-audio", type=float, default=1.0, help="min. audio before the first decode (app: 1.0 s)")
    ap.add_argument("--stream-seconds", type=float, default=60.0)
    ap.add_argument("--profile", default="nord_ce4_fused", choices=list(PROFILES))
    ap.add_argument("--limit", type=int, default=0, help="only first N utterances (smoke test)")
    ap.add_argument("--no-agreement", action="store_true", help="show the newest decode as is (no local agreement)")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        selftest()
        return

    if "--lang" not in sys.argv:   # eval_m01 picks its text normaliser from the command line
        sys.argv += ["--lang", args.lang]
    import eval_m01 as E   # data loading, log-mel, models and WER exactly as in the offline eval

    items = E.load_set(Path(args.data), args.set)
    if args.limit:
        items = items[: args.limit]
    model = E.load_model(args.model, args.lang)
    if model is None:
        sys.exit(f"model {args.model} not found")
    n_forced = len(model.forced)

    def decode(audio):
        text, ngen, _ = model.transcribe(E.log_mel(audio, model.n_mels), ngram=3)
        return text, ngen

    streams = build_streams(items, E.read_audio, args.stream_seconds)
    total_audio = sum(len(s[1]) for s in streams) / SR
    print(f"{len(items)} utterances -> {len(streams)} streams, {total_audio / 60:.1f} min audio, "
          f"profile {args.profile}, step {args.step} s")

    stamp = time.strftime("%Y%m%d_%H%M%S")
    lines = [f"Streaming simulation {stamp}: set {args.set}, model {args.model}, profile {args.profile}, "
             f"step {args.step} s, min audio {args.min_audio} s, streams ~{args.stream_seconds:.0f} s "
             f"({len(items)} utterances, {total_audio / 60:.1f} min)"]
    priv = Path(args.data) / "results"
    priv.mkdir(parents=True, exist_ok=True)
    for cap in args.caps:
        t0 = time.time()
        pairs_f, pairs_n, lat, gaps, n_dec, comp, revs = [], [], [], [], 0, 0.0, 0
        hyp_rows = []
        for k, (ids, pcm, ref) in enumerate(streams):
            r = simulate_stream(pcm, decode, cap, args.step, args.min_audio, args.profile, n_forced, agreement=not args.no_agreement)
            pairs_f.append((ref, r["final_flush"])); pairs_n.append((ref, r["final_noflush"]))
            lat += r["latency"]; gaps += r["gaps"]; n_dec += r["n_dec"]; comp += r["compute_s"]; revs += r["revisions"]
            hyp_rows.append({"stream": k, "ids": ids, "ref": ref, "flush": r["final_flush"],
                             "noflush": r["final_noflush"]})
            print(f"  cap {cap:g} s: stream {k + 1}/{len(streams)} ({time.time() - t0:.0f} s)", flush=True)
        wf, S, D, I, N = E.corpus_wer(pairs_f, E.norm_basic)
        wn = E.corpus_wer(pairs_n, E.norm_basic)[0]
        cf = E.cer(pairs_f, E.norm_basic)
        lat = np.array(lat)
        line = (f"cap {cap:4.1f} s | WER flush {100 * wf:5.1f}% (S/D/I {S}/{D}/{I} of {N}) | "
                f"WER no-flush {100 * wn:5.1f}% | CER flush {100 * cf:5.1f}% | "
                f"first-display latency mean {lat.mean():.2f} s, p90 {np.percentile(lat, 90):.2f} s | "
                f"update interval median {np.median(gaps):.2f} s | decodes {n_dec}, "
                f"device compute / audio {comp / total_audio:.2f} | "
                f"word revisions/min {revs / (total_audio / 60):.1f} | "
                f"agreement {'off' if args.no_agreement else 'on'}, step {args.step} s")
        print(line)
        lines.append(line)
        with open(priv / f"streamsim_{stamp}_cap{cap:g}.json", "w", encoding="utf-8") as f:
            json.dump(hyp_rows, f, ensure_ascii=False, indent=1)

    Path("results").mkdir(exist_ok=True)
    out = Path("results") / f"streamsim_{stamp}.txt"
    out.write_text("\n".join(lines) + "\n")
    print("\n" + "\n".join(lines) + f"\n\nSaved {out} (per-stream text in {priv}, keep out of git)")


if __name__ == "__main__":
    main()
