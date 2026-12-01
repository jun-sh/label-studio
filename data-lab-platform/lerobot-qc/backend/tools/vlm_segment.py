#!/usr/bin/env python3
"""Segment episode videos into SOP steps with a VLM; optionally score against human labels.

    tools/serve_vlm.sh &                      # local Qwen3-VL on 127.0.0.1:8100
    python tools/vlm_segment.py --dataset <lerobot dataset root> \
        --sop sop_templates/box_transport_v1.sop.json --out pred.json \
        [--episodes 0,1,2] [--fps 2] [--compare] [--workers 4]

--out is written in the shape tools/sop_check.py reads ({"episodes": {ep: {"subtasks": [...]}}}).
--compare scores each episode against <dataset>/meta/lerobot_annotations.json: frame accuracy,
macro F1, edit score, boundary error, and whether both timelines give the same SOP verdicts.
Nothing is written into the dataset.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from segment_agreement import agreement, violation_agreement  # noqa: E402
from sop_conformance import check_episode, load_template  # noqa: E402
from step_segmenter import episode_video_spans, segment_episode  # noqa: E402


def _violations(res: dict) -> set[tuple[str, str]]:
    return {(v["type"], v["step"] or "") for c in res["cycles"] for v in c["violations"]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", required=True, type=Path)
    ap.add_argument("--sop", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--episodes", help="comma-separated episode indexes (default: all, or all annotated with --compare)")
    ap.add_argument("--video-key", help="video feature to use (default: first)")
    ap.add_argument("--fps", type=float, default=2.0, help="frame sampling rate sent to the model")
    ap.add_argument("--base-url", default="http://127.0.0.1:8100/v1")
    ap.add_argument("--model", default="step-vlm")
    ap.add_argument("--workers", type=int, default=4, help="concurrent requests")
    ap.add_argument("--compare", action="store_true", help="score against meta/lerobot_annotations.json")
    args = ap.parse_args(argv)

    sop_raw = json.loads(args.sop.read_text(encoding="utf-8"))
    template = load_template(sop_raw)
    spans = episode_video_spans(args.dataset, args.video_key)

    refs: dict[int, list] = {}
    if args.compare:
        ann = json.loads((args.dataset / "meta" / "lerobot_annotations.json").read_text(encoding="utf-8"))
        refs = {int(k): v["subtasks"] for k, v in ann.get("episodes", {}).items() if v.get("subtasks")}
    if args.episodes:
        episodes = [int(e) for e in args.episodes.split(",") if e.strip()]
    else:
        episodes = sorted(refs) if args.compare else sorted(spans)
    missing = [e for e in episodes if e not in spans]
    if missing:
        print(f"episodes without video: {missing}", file=sys.stderr)
        return 2

    results: dict[int, dict] = {}
    started = time.time()
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {
            pool.submit(segment_episode, spans[e], sop_raw, fps=args.fps, base_url=args.base_url, model=args.model): e
            for e in episodes
        }
        for fut in as_completed(futures):
            ep = futures[fut]
            try:
                results[ep] = fut.result()
            except Exception as exc:  # one bad episode must not lose the batch
                results[ep] = {"subtasks": [], "error": f"{type(exc).__name__}: {exc}"}
            r = results[ep]
            note = r.get("error") or f"{len(r['subtasks'])} segments, {r.get('usage', {}).get('prompt_tokens', '?')} prompt tokens"
            print(f"ep {ep}: {note}", flush=True)
    elapsed = time.time() - started

    out_eps: dict[str, dict] = {}
    scores: dict[int, dict] = {}
    for ep in sorted(results):
        r = results[ep]
        entry = {"subtasks": r["subtasks"], "source": "vlm", "model": args.model, "fps": args.fps}
        if "error" in r:
            entry["error"] = r["error"]
        out_eps[str(ep)] = entry
        if args.compare and ep in refs and "error" not in r:
            duration = spans[ep].duration
            s = agreement(r["subtasks"], refs[ep], duration)
            s["sop"] = violation_agreement(
                _violations(check_episode(r["subtasks"], template, episode_start=0.0, episode_end=duration)),
                _violations(check_episode(refs[ep], template, episode_start=0.0, episode_end=duration)),
            )
            scores[ep] = s

    report: dict = {"episodes": out_eps, "model": args.model, "fps": args.fps, "elapsed_s": round(elapsed, 1)}
    if scores:
        def mean(key):
            return round(statistics.fmean(s[key] for s in scores.values()), 4)

        medians = [s["boundary_mae_s"]["median"] for s in scores.values() if s["boundary_mae_s"]["median"] is not None]
        summary = {
            "episodes": len(scores),
            "frame_accuracy": mean("frame_accuracy"),
            "macro_f1": mean("macro_f1"),
            "edit_score": round(statistics.fmean(s["edit_score"] for s in scores.values()), 2),
            "boundary_median_s": round(statistics.median(medians), 3) if medians else None,
            "same_sop_verdict": sum(s["sop"]["same_verdict"] for s in scores.values()),
        }
        report["agreement"] = {"summary": summary, "per_episode": {str(k): v for k, v in sorted(scores.items())}}
        print(f"agreement over {summary['episodes']} episodes: frame acc {summary['frame_accuracy']:.1%}, "
              f"macro F1 {summary['macro_f1']:.3f}, edit {summary['edit_score']:.1f}, "
              f"boundary median {summary['boundary_median_s']} s, "
              f"same SOP verdict {summary['same_sop_verdict']}/{summary['episodes']}")
        labels = sorted({lbl for s in scores.values() for lbl in s["per_label"]})
        print("per-label F1 (mean over episodes where the label is in the reference):")
        for lbl in labels:
            f1s = [s["per_label"][lbl]["f1"] for s in scores.values() if s["per_label"].get(lbl, {}).get("ref_s", 0) > 0]
            if f1s:
                print(f"  {lbl:<10} {statistics.fmean(f1s):.3f}  (n={len(f1s)})")

    errors = sum("error" in r for r in results.values())
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{len(results) - errors}/{len(results)} episodes segmented in {elapsed:.0f} s -> {args.out}")
    return 1 if errors == len(results) else 0


if __name__ == "__main__":
    sys.exit(main())
