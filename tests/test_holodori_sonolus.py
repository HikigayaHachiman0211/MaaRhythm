import gzip
import io
import json

import pytest

from tools import download_holodori_sonolus as downloader
from tools.import_holodori_sonolus import convert, main


def entity(kind, values, name=None):
    return {"archetype": kind, "data": [{"name": k, "value": v} for k, v in values.items()],
            **({"name": name} if name is not None else {})}


def note(beat, lane, **extra):
    return {"#BEAT": beat, "#TIMESCALE_GROUP": "0", "lane": lane, "size": 1,
            "direction": 0, "connectorEase": 1, "isAttached": 0, **extra}


def packed(entities):
    return gzip.compress(json.dumps({"bgmOffset": 0, "entities": entities}).encode())


def test_slide_samples_bpm_change_and_critical_flick():
    raw = packed([
        entity("#BPM_CHANGE", {"#BEAT": 0, "#BPM": 120}),
        entity("#BPM_CHANGE", {"#BEAT": 1, "#BPM": 60}),
        entity("NormalHeadTapNote", note(0, -1, activeHead="head"), "head"),
        entity("CriticalTailFlickNote", note(2, 1, activeHead="head"), "tail"),
        entity("Connector", {"head": "head", "tail": "tail", "activeHead": "head", "activeTail": "tail"}),
    ])
    result = convert(raw, "m0001", "expert", 2, [0, 1500])
    assert result["timeline_verified"]
    slide = result["notes"][0]
    assert slide["flickDirection"] == "up"
    assert [(point["timeMs"], point["lane"]) for point in slide["path"]] == [
        (0, 4), (500, 5.5), (1500, 6),
    ]
    with pytest.raises(ValueError, match="Reference scoring times differ"):
        convert(raw, "m0001", "expert", 2, [0, 1490])
    unverified = convert(raw, "m0001", "expert", 2, [0, 1490], allow_unverified_timeline=True)
    assert unverified["expected_combo"] == 2
    assert not unverified["timeline_verified"]
    with pytest.raises(ValueError, match="Expected 3 judgments"):
        convert(raw, "m0001", "expert", 3)


def test_converter_rejects_incomplete_source_without_replacing_existing(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "m0001-expert.sonolus").write_bytes(b"incomplete")
    metadata = tmp_path / "metadata"
    metadata.mkdir()
    (metadata / "MusicDifficultyChart.json").write_text(json.dumps([
        {"music_id": "m0001", "difficulty_type": 4, "data": {"fullComboNoteCount": 2}}
    ]))
    target = tmp_path / "charts" / "holodori" / "m0001_expert.json"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"keep this")
    assert main([str(source), "--metadata-dir", str(metadata), "--charts-dir", str(target.parent.parent)]) == 1
    assert target.read_bytes() == b"keep this"


def test_converter_can_resume_without_overwriting_a_different_chart(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "m0001-expert.sonolus").write_bytes(packed([
        entity("#BPM_CHANGE", {"#BEAT": 0, "#BPM": 120}),
        entity("NormalTapNote", note(1, 0), "one"),
    ]))
    metadata = tmp_path / "metadata"
    metadata.mkdir()
    (metadata / "MusicDifficultyChart.json").write_text(json.dumps([
        {"music_id": "m0001", "difficulty_type": 4, "data": {"fullComboNoteCount": 1}}
    ]))
    args = [str(source), "--metadata-dir", str(metadata), "--charts-dir", str(tmp_path / "charts")]
    assert main(args) == 0
    target = tmp_path / "charts" / "holodori" / "m0001_expert.json"
    original = target.read_bytes()
    assert main(args) == 0
    assert target.read_bytes() == original
    target.write_text('{}')
    assert main(args) == 1
    assert target.read_text() == '{}'


def test_download_is_validated_and_resumable(tmp_path, monkeypatch):
    raw = packed([entity("#BPM_CHANGE", {"#BEAT": 0, "#BPM": 120})])
    requests = []

    def fetch(request, timeout):
        requests.append(request.full_url)
        return io.BytesIO(raw)

    monkeypatch.setattr(downloader, "urlopen", fetch)
    assert downloader.download_one("m0001", "expert", tmp_path, timeout=1, retries=0)[1] == "downloaded"
    assert downloader.download_one("m0001", "expert", tmp_path, timeout=1, retries=0)[1] == "cached"
    assert len(requests) == 1
    assert (tmp_path / "m0001-expert.sonolus").read_bytes() == raw
    (tmp_path / "m0001-expert.sonolus").write_bytes(b"partial")
    assert "invalid existing file" in downloader.download_one("m0001", "expert", tmp_path, timeout=1, retries=0)[1]
    assert (tmp_path / "m0001-expert.sonolus").read_bytes() == b"partial"
