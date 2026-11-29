"""VLM step segmenter (no model needed: HTTP is mocked) and segment agreement metrics."""

from __future__ import annotations

import json
from pathlib import Path

import av
import numpy as np
import pandas as pd
import pytest

import step_segmenter
from segment_agreement import agreement, grid_labels, violation_agreement
from step_segmenter import (
    VideoSpan,
    build_messages,
    episode_video_spans,
    parse_segments,
    sample_frames,
    segment_episode,
    step_vocabulary,
)

SOP = {
    "sop_id": "t",
    "task": "pick and place",
    "steps": [{"id": "reach", "description": "move to it"}, {"id": "grasp"}, {"id": "release"}],
    "ignore_labels": ["idle"],
    "ignore_descriptions": {"idle": "nothing happening"},
}
LABELS = {"reach", "grasp", "release", "idle"}


def _write_video(path: Path, seconds: float, fps: int = 10) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with av.open(str(path), "w") as out:
        stream = out.add_stream("mpeg4", rate=fps)
        stream.width, stream.height, stream.pix_fmt = 64, 48, "yuv420p"
        for k in range(int(seconds * fps)):
            img = np.full((48, 64, 3), (k * 7) % 255, dtype=np.uint8)
            for packet in stream.encode(av.VideoFrame.from_ndarray(img, format="rgb24")):
                out.mux(packet)
        for packet in stream.encode():
            out.mux(packet)


@pytest.fixture()
def dataset(tmp_path: Path) -> Path:
    root = tmp_path / "ds"
    key = "observation.images.cam"
    (root / "meta" / "episodes" / "chunk-000").mkdir(parents=True)
    (root / "meta" / "info.json").write_text(json.dumps({
        "features": {key: {"dtype": "video"}, "action": {"dtype": "float32"}},
        "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
    }))
    pd.DataFrame({
        "episode_index": [0, 1],
        f"videos/{key}/chunk_index": [0, 0],
        f"videos/{key}/file_index": [0, 0],
        f"videos/{key}/from_timestamp": [0.0, 3.0],
        f"videos/{key}/to_timestamp": [3.0, 5.0],
    }).to_parquet(root / "meta" / "episodes" / "chunk-000" / "file-000.parquet")
    _write_video(root / "videos" / key / "chunk-000" / "file-000.mp4", 5.0)
    return root


def test_episode_spans_from_lerobot_v3_meta(dataset: Path):
    spans = episode_video_spans(dataset)
    assert sorted(spans) == [0, 1]
    assert spans[1].start_s == 3.0 and spans[1].duration == 2.0
    assert spans[1].path.name == "file-000.mp4" and spans[1].path.exists()
    with pytest.raises(ValueError):
        episode_video_spans(dataset, "observation.images.nope")


def test_sample_frames_are_relative_to_episode(dataset: Path):
    frames = sample_frames(episode_video_spans(dataset)[1], fps=2)
    assert [t for t, _ in frames] == [0.0, 0.5, 1.0, 1.5]
    assert all(jpeg[:2] == b"\xff\xd8" for _, jpeg in frames)


def test_prompt_carries_vocabulary_and_timestamps():
    assert step_vocabulary(SOP)[-1] == ("idle", "nothing happening")
    msgs = build_messages([(0.0, b"x"), (0.5, b"y")], SOP, duration=1.0)
    assert "reach: move to it" in msgs[0]["content"] and "pick and place" in msgs[0]["content"]
    texts = [c["text"] for c in msgs[1]["content"] if c["type"] == "text"]
    assert "t=0.50s" in texts
    assert sum(c["type"] == "image_url" for c in msgs[1]["content"]) == 2


def test_parse_segments_cleans_model_output():
    text = 'sure: {"segments": [' \
        '{"label": "grasp", "start": 2.0, "end": 4.0},' \
        '{"label": "reach", "start": -1, "end": 2.5},' \
        '{"label": "dance", "start": 4, "end": 5},' \
        '{"label": "grasp", "start": 4.0, "end": 4.5},' \
        '{"label": "release", "start": 4.5, "end": 99}]}'
    assert parse_segments(text, LABELS, duration=6.0) == [
        {"label": "reach", "start": 0.0, "end": 2.5},
        {"label": "grasp", "start": 2.5, "end": 4.5},
        {"label": "release", "start": 4.5, "end": 6.0},
    ]
    with pytest.raises(ValueError):
        parse_segments("no json here", LABELS, 1.0)


def test_segment_episode_with_mocked_server(dataset: Path, monkeypatch):
    seen = {}

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": json.dumps({"segments": [
                {"label": "reach", "start": 0, "end": 1}, {"label": "release", "start": 1, "end": 2}]})}}],
                "usage": {"prompt_tokens": 123}}

    def fake_post(url, json, headers, timeout):
        seen["url"], seen["body"] = url, json
        return Resp()

    monkeypatch.setattr(step_segmenter.httpx, "post", fake_post)
    out = segment_episode(episode_video_spans(dataset)[1], SOP, fps=2, base_url="http://h:1/v1/", model="m")
    assert seen["url"] == "http://h:1/v1/chat/completions"
    schema = seen["body"]["response_format"]["json_schema"]["schema"]
    assert schema["properties"]["segments"]["items"]["properties"]["label"]["enum"] == ["reach", "grasp", "release", "idle"]
    assert out["frames"] == 4 and out["usage"]["prompt_tokens"] == 123
    assert [s["label"] for s in out["subtasks"]] == ["reach", "release"]


def test_agreement_metrics():
    ref = [{"label": "reach", "start": 0, "end": 2}, {"label": "grasp", "start": 2, "end": 4}]
    assert agreement(ref, ref, 4.0)["frame_accuracy"] == 1.0
    pred = [{"label": "reach", "start": 0, "end": 3}, {"label": "grasp", "start": 3, "end": 4}]
    a = agreement(pred, ref, 4.0)
    assert 0.7 < a["frame_accuracy"] < 0.8
    assert a["edit_score"] == 100.0  # same order, only boundaries differ
    assert a["boundary_mae_s"]["median"] == 0.5  # reach 0 vs 0, grasp 2 vs 3
    assert a["per_label"]["reach"]["recall"] == 1.0 and a["per_label"]["grasp"]["recall"] == 0.5
    wrong = agreement([{"label": "grasp", "start": 0, "end": 4}], ref, 4.0)
    assert wrong["edit_score"] == 50.0


def test_grid_fills_gaps_and_violation_agreement():
    assert grid_labels([{"label": "a", "start": 0.1, "end": 0.2}], 0.3, hz=10) == ["idle", "a", "idle", "idle"]
    v = violation_agreement({("missing_step", "place")}, {("missing_step", "place"), ("repeated_step", "lift")})
    assert v == {"same_verdict": True, "true_positive": 1, "false_positive": 0, "false_negative": 1}
    assert violation_agreement(set(), {("x", "y")})["same_verdict"] is False
