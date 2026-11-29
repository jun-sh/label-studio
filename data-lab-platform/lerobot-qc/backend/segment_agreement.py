"""Agreement between a predicted step timeline and a reference (human) one.

Standard temporal action segmentation metrics, computed on a fixed time grid:
    frame_accuracy   share of grid points with the same label
    per_label        precision / recall / F1 per label over grid points
    macro_f1         mean F1 over labels present in the reference
    edit_score       100 * (1 - Levenshtein / max length) over the collapsed label sequences
    boundary_mae_s   per reference segment start, distance to the nearest predicted start of
                     the same label (median and mean over matched starts)
Uncovered time counts as ``fill`` (default "idle").
"""

from __future__ import annotations

import statistics
from typing import Any


def grid_labels(segments: list[dict[str, Any]], duration: float, hz: float = 10.0, fill: str = "idle") -> list[str]:
    n = int(duration * hz) + 1
    out = [fill] * n
    for seg in sorted(segments or [], key=lambda s: float(s["start"])):
        a = max(0, int(round(float(seg["start"]) * hz)))
        b = min(n, int(round(float(seg["end"]) * hz)))
        for k in range(a, b):
            out[k] = str(seg["label"])
    return out


def _collapse(labels: list[str], ignore: set[str]) -> list[str]:
    out: list[str] = []
    for lbl in labels:
        if lbl in ignore:
            continue
        if not out or out[-1] != lbl:
            out.append(lbl)
    return out


def _levenshtein(a: list[str], b: list[str]) -> int:
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


def agreement(
    pred: list[dict[str, Any]],
    ref: list[dict[str, Any]],
    duration: float,
    *,
    hz: float = 10.0,
    fill: str = "idle",
    ignore_in_edit: set[str] | None = None,
) -> dict[str, Any]:
    ignore = {fill} if ignore_in_edit is None else ignore_in_edit
    p, r = grid_labels(pred, duration, hz, fill), grid_labels(ref, duration, hz, fill)
    total = len(r)
    acc = sum(x == y for x, y in zip(p, r)) / total if total else 0.0

    per_label: dict[str, dict[str, float]] = {}
    for lbl in sorted(set(p) | set(r)):
        tp = sum(x == lbl and y == lbl for x, y in zip(p, r))
        n_pred, n_ref = p.count(lbl), r.count(lbl)
        prec = tp / n_pred if n_pred else 0.0
        rec = tp / n_ref if n_ref else 0.0
        f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
        per_label[lbl] = {"precision": round(prec, 4), "recall": round(rec, 4), "f1": round(f1, 4), "ref_s": round(n_ref / hz, 2)}
    ref_labels = [lbl for lbl in per_label if per_label[lbl]["ref_s"] > 0]
    macro_f1 = statistics.fmean(per_label[l]["f1"] for l in ref_labels) if ref_labels else 0.0

    cp, cr = _collapse(p, ignore), _collapse(r, ignore)
    denom = max(len(cp), len(cr))
    edit = 100.0 * (1 - _levenshtein(cp, cr) / denom) if denom else 100.0

    errors: list[float] = []
    for seg in ref or []:
        if seg["label"] in ignore:
            continue
        starts = [float(s["start"]) for s in pred or [] if s["label"] == seg["label"]]
        if starts:
            errors.append(min(abs(float(seg["start"]) - s) for s in starts))
    return {
        "frame_accuracy": round(acc, 4),
        "macro_f1": round(macro_f1, 4),
        "edit_score": round(edit, 2),
        "boundary_mae_s": {
            "matched": len(errors),
            "median": round(statistics.median(errors), 3) if errors else None,
            "mean": round(statistics.fmean(errors), 3) if errors else None,
        },
        "per_label": per_label,
    }


def violation_agreement(pred_violations: set[tuple[str, str]], ref_violations: set[tuple[str, str]]) -> dict[str, Any]:
    """Does the automatic timeline lead to the same SOP verdicts as the human one?"""
    tp = len(pred_violations & ref_violations)
    return {
        "same_verdict": (not pred_violations) == (not ref_violations),
        "true_positive": tp,
        "false_positive": len(pred_violations - ref_violations),
        "false_negative": len(ref_violations - pred_violations),
    }
