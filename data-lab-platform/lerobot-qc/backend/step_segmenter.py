"""Automatic step segmentation of an episode video with a VLM behind an OpenAI-compatible API.

Frames are sampled at a fixed rate, sent in one request with their timestamps, and the model
returns a step timeline in the same ``{"label", "start", "end"}`` shape human annotators produce,
so the output feeds ``sop_conformance`` directly. The step vocabulary and definitions come from
the SOP template (``steps[].description`` and ``ignore_descriptions``).

Serve a local model with ``tools/serve_vlm.sh``; video never leaves the host.
"""

from __future__ import annotations

import base64
import io
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx


@dataclass(frozen=True)
class VideoSpan:
    path: Path
    start_s: float
    end_s: float

    @property
    def duration(self) -> float:
        return self.end_s - self.start_s


def episode_video_spans(dataset_root: Path, video_key: str | None = None) -> dict[int, VideoSpan]:
    """Map episode index -> its slice of a LeRobot v3 video file (several episodes per mp4)."""
    import pandas as pd

    info = json.loads((dataset_root / "meta" / "info.json").read_text(encoding="utf-8"))
    video_keys = [k for k, v in info["features"].items() if v.get("dtype") == "video"]
    if not video_keys:
        raise ValueError(f"{dataset_root}: dataset has no video feature")
    key = video_key or video_keys[0]
    if key not in video_keys:
        raise ValueError(f"{dataset_root}: unknown video key {key!r}; have {video_keys}")
    pattern = info.get("video_path") or "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4"
    prefix = f"videos/{key}/"
    cols = ["episode_index", prefix + "chunk_index", prefix + "file_index", prefix + "from_timestamp", prefix + "to_timestamp"]
    spans: dict[int, VideoSpan] = {}
    for parquet in sorted((dataset_root / "meta" / "episodes").glob("chunk-*/*.parquet")):
        df = pd.read_parquet(parquet, columns=cols)
        for row in df.itertuples(index=False):
            ep, chunk, file_idx, t0, t1 = row
            rel = pattern.format(video_key=key, chunk_index=int(chunk), file_index=int(file_idx))
            spans[int(ep)] = VideoSpan(dataset_root / rel, float(t0), float(t1))
    return spans


def sample_frames(span: VideoSpan, fps: float, *, jpeg_quality: int = 85) -> list[tuple[float, bytes]]:
    """Return (seconds from episode start, JPEG bytes) at ``fps`` within the episode span."""
    import av

    if fps <= 0:
        raise ValueError("fps must be > 0")
    step = 1.0 / fps
    targets = [span.start_s + k * step for k in range(int(span.duration * fps) + 1)]
    targets = [t for t in targets if t < span.end_s]
    out: list[tuple[float, bytes]] = []
    with av.open(str(span.path)) as container:
        stream = container.streams.video[0]
        container.seek(int(max(0.0, span.start_s - 1.0) / stream.time_base), stream=stream, backward=True)
        i = 0
        prev = None  # (time, frame) of the last decoded frame before the current target
        for frame in container.decode(stream):
            if frame.pts is None:
                continue
            t = float(frame.pts * stream.time_base)
            while i < len(targets) and t >= targets[i]:
                # Pick whichever decoded frame is closer to the target time.
                pick = frame if prev is None or abs(t - targets[i]) <= abs(prev[0] - targets[i]) else prev[1]
                buf = io.BytesIO()
                pick.to_image().save(buf, format="JPEG", quality=jpeg_quality)
                out.append((round(targets[i] - span.start_s, 3), buf.getvalue()))
                i += 1
            if i >= len(targets) or t >= span.end_s:
                break
            prev = (t, frame)
    return out


def step_vocabulary(sop: dict[str, Any]) -> list[tuple[str, str]]:
    """(label, definition) for every label the model may emit: SOP steps, then ignored labels."""
    vocab = [(str(s["id"]), str(s.get("description") or "")) for s in sop["steps"]]
    ignore_desc = sop.get("ignore_descriptions") or {}
    vocab += [(str(lbl), str(ignore_desc.get(lbl) or "")) for lbl in sop.get("ignore_labels") or []]
    return vocab


SYSTEM_PROMPT = """You segment robot/worker videos into procedure steps.
Task: {task}

Allowed step labels, in standard order (a video may contain several cycles of this order,
and steps may be skipped, repeated or out of order: report what you SEE, not the standard):
{vocab}

Rules:
- Cover the whole video from 0 to {duration:.2f} seconds with non-overlapping segments.
- Each segment: label from the list above, start and end in seconds (use the frame timestamps).
- Merge consecutive frames with the same step into one segment.
- Boundaries follow the definitions (e.g. a step ends exactly when the next step's entry condition is met).
- Output JSON only: {{"segments": [{{"label": "...", "start": 0.0, "end": 1.5}}, ...]}}"""


def build_messages(frames: list[tuple[float, bytes]], sop: dict[str, Any], duration: float) -> list[dict[str, Any]]:
    vocab = "\n".join(f"- {label}: {desc}" if desc else f"- {label}" for label, desc in step_vocabulary(sop))
    system = SYSTEM_PROMPT.format(task=sop.get("task") or "(not given)", vocab=vocab, duration=duration)
    content: list[dict[str, Any]] = [
        {"type": "text", "text": f"{len(frames)} frames from a {duration:.2f} s video, in time order."}
    ]
    for t, jpeg in frames:
        content.append({"type": "text", "text": f"t={t:.2f}s"})
        content.append(
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()}}
        )
    content.append({"type": "text", "text": "Return the step segments as JSON."})
    return [{"role": "system", "content": system}, {"role": "user", "content": content}]


def response_schema(labels: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "segments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string", "enum": labels},
                        "start": {"type": "number"},
                        "end": {"type": "number"},
                    },
                    "required": ["label", "start", "end"],
                },
            }
        },
        "required": ["segments"],
    }


def call_vlm(
    messages: list[dict[str, Any]],
    labels: list[str],
    *,
    base_url: str,
    model: str,
    api_key: str = "EMPTY",
    timeout_s: float = 600.0,
    max_tokens: int = 4096,
) -> tuple[str, dict[str, Any]]:
    """Return (message text, usage). Uses JSON-schema constrained decoding where supported."""
    body = {
        "model": model,
        "messages": messages,
        "temperature": 0.0,
        "max_tokens": max_tokens,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "step_segments", "schema": response_schema(labels)},
        },
    }
    resp = httpx.post(
        base_url.rstrip("/") + "/chat/completions",
        json=body,
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=timeout_s,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["choices"][0]["message"]["content"] or "", data.get("usage") or {}


def parse_segments(text: str, labels: set[str], duration: float) -> list[dict[str, Any]]:
    """Parse model output into clean, sorted, non-overlapping segments within [0, duration]."""
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ValueError(f"no JSON object in model output: {text[:200]!r}")
    raw = json.loads(match.group(0)).get("segments") or []
    segs = []
    for item in raw:
        try:
            label, start, end = str(item["label"]), float(item["start"]), float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if label not in labels:
            continue
        start, end = max(0.0, min(start, duration)), max(0.0, min(end, duration))
        if end > start:
            segs.append({"label": label, "start": start, "end": end})
    segs.sort(key=lambda s: (s["start"], s["end"]))
    out: list[dict[str, Any]] = []
    for s in segs:
        if out and s["start"] < out[-1]["end"]:
            s = {**s, "start": out[-1]["end"]}  # later segment yields to the earlier one
            if s["end"] <= s["start"]:
                continue
        if out and out[-1]["label"] == s["label"] and s["start"] - out[-1]["end"] < 1e-6:
            out[-1]["end"] = s["end"]
        else:
            out.append(s)
    return [{"label": s["label"], "start": round(s["start"], 3), "end": round(s["end"], 3)} for s in out]


def segment_episode(span: VideoSpan, sop: dict[str, Any], *, fps: float, base_url: str, model: str, **kw: Any) -> dict[str, Any]:
    frames = sample_frames(span, fps)
    if not frames:
        raise ValueError(f"no frames decoded from {span.path} [{span.start_s}, {span.end_s}]")
    labels = [label for label, _ in step_vocabulary(sop)]
    text, usage = call_vlm(build_messages(frames, sop, span.duration), labels, base_url=base_url, model=model, **kw)
    return {
        "subtasks": parse_segments(text, set(labels), span.duration),
        "frames": len(frames),
        "usage": usage,
    }
