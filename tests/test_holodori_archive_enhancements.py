"""Tests for Holodori archive asset sync, jacket visual matching, multi-skin vision, and bilingual catalog."""

from __future__ import annotations

import csv
import gzip
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from maarhythm.config.models import GameId
from maarhythm.maa_plugins.rhythm_plugins import IdentifyLiveSongAction
from maarhythm.maa_plugins.runtime import CustomAction
from maarhythm.rhythm.chart_cache import ChartRepository
from maarhythm.rhythm.highway import HighwayTransform, detect_highway_state, get_highway_spec
from maarhythm.rhythm.jacket_matcher import JacketIndex
from maarhythm.rhythm.live_feedback import detect_fast_slow_badge
from maarhythm.rhythm.result import find_modal_button, parse_live_result
from maarhythm.rhythm.song_catalog import SongCatalog
from maarhythm.rhythm.vision_player import VisionNoteDetector, VisionNoteKind
from tools.sync_holodori_archive import audit_charts_against_audio, enrich_chart_library_zip, sync_all

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE_ROOT = Path(r"E:\holodori-archive")


def _build_mini_archive(root: Path) -> Path:
    data = root / "data"
    out_jackets = root / "out" / "images" / "jacket"
    out_skins = root / "out" / "images" / "live_skin"
    out_audio = root / "out" / "audio" / "music"
    for folder in (data, out_jackets, out_skins, out_audio):
        folder.mkdir(parents=True, exist_ok=True)

    manifest = {
        "revision": 999,
        "game": {"version": "1.3.1"},
        "characters": [
            {"id": "00001", "name": "時乃空", "name_en": "Tokino Sora", "name_ja": "ときのそら", "gens": ["0期生"]},
            {"id": "00023", "name": "寶鐘瑪琳", "name_en": "Houshou Marine", "name_ja": "宝鐘マリン", "gens": ["3期生"]},
        ],
    }
    (data / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    # Distinct synthetic jacket textures for m0001, m0002, and identical duplicate m9999 == m0001.
    img_a = np.zeros((64, 64, 3), dtype=np.uint8)
    img_a[:32, :] = (240, 60, 40)
    img_a[32:, :32] = (30, 210, 80)
    img_a[32:, 32:] = (50, 90, 250)
    Image.fromarray(img_a).save(out_jackets / "img_music_jacket_m0001.png")
    Image.fromarray(img_a).save(out_jackets / "img_music_jacket_m9999.png")

    img_b = np.zeros((64, 64, 3), dtype=np.uint8)
    img_b[:, :32] = (20, 220, 230)
    img_b[:32, 32:] = (230, 200, 30)
    img_b[32:, 32:] = (180, 40, 170)
    Image.fromarray(img_b).save(out_jackets / "img_music_jacket_m0002.png")

    jackets_payload = {
        "category": "jacket",
        "items": [
            {
                "id": "img_music_jacket_m0001",
                "sub": "m0001",
                "title": "Shiny Smily Story (2022 ver.)",
                "files": ["images/jacket/img_music_jacket_m0001.png"],
                "sha256": "same_sha",
                "chars": ["00001"],
                "gen": ["0期生"],
            },
            {
                "id": "img_music_jacket_m0002",
                "sub": "m0002",
                "title": "Dead Ma\u2019am\u2019s Chest",
                "t": {"ja": "幽霊船戦"},
                "files": ["images/jacket/img_music_jacket_m0002.png"],
                "sha256": "diff_sha",
                "chars": ["00023"],
                "gen": ["3期生"],
            },
            {
                "id": "img_music_jacket_m9999",
                "sub": "m9999",
                "title": "Shiny Smily Story (2022 ver.)",
                "files": ["images/jacket/img_music_jacket_m9999.png"],
                "sha256": "same_sha",
                "chars": ["00001"],
                "gen": ["0期生"],
            },
        ],
    }
    with gzip.open(data / "jacket.json.gz", "wt", encoding="utf-8") as gz:
        json.dump(jackets_payload, gz, ensure_ascii=False)

    # Minimal valid MPEG-1 Layer III frames (128 kbps @ 44100 Hz -> 417 bytes/frame, 1152 samples).
    # 200 frames ~= 5.22 seconds.
    mp3_frame = b"\xff\xfb\x90\x00" + (b"\x00" * (417 - 4))
    (out_audio / "music_short_m0002.mp3").write_bytes(mp3_frame * 200)

    # Minimal skin sprite & lane bar files.
    Image.new("RGBA", (32, 32), (74, 213, 254, 255)).save(out_skins / "img_live_skin_note_detail_default-01-normal.png")
    Image.new("RGBA", (32, 32), (62, 158, 181, 255)).save(out_skins / "img_live_skin_lane_bar_default-01.png")
    return root


def test_sync_holodori_archive_metadata_jackets_audio_audit_and_zip_enrichment(tmp_path: Path) -> None:
    mini = _build_mini_archive(tmp_path / "arch")
    out_dir = tmp_path / "derived"
    chart_zip = tmp_path / "charts.zip"
    chart_payload = json.dumps(
        {
            "laneCount": 12,
            "expected_combo": 1,
            "source_sha256": "a" * 64,
            "timeline_verified": False,
            "notes": [{"id": "n0", "type": "tap", "timeMs": 4200, "lane": 2}],
        }
    ).encode("utf-8")
    with zipfile.ZipFile(chart_zip, "w") as zf:
        zf.writestr("m0002_expert.json", chart_payload)
        zf.writestr("catalog.csv", "song_id,title_ja,expert_level,expert_combo,expert_available\nm0002,幽霊船戦,29,1242,True\n")
        zf.writestr("unavailable-charts.csv", "chart,reason\n")
    chart_zip.with_suffix(".zip.report.json").write_text(json.dumps({"available": 1}), encoding="utf-8")

    summary = sync_all(
        archive_root=mini,
        output_dir=out_dir,
        enrich_chart_zip=chart_zip,
        audit_charts=chart_zip,
    )
    assert summary["songs"] == 3
    assert summary["jackets"] == 3
    assert summary["total_derived_bytes"] < 2 * 1024 * 1024
    assert summary["audio_audit"]["checked"] == 1
    assert summary["audio_audit"]["anomalies"] == []

    meta = json.loads((out_dir / "holodori_archive_meta.json").read_text(encoding="utf-8"))
    assert "Dead Ma'am's Chest" in meta["songs"]["m0002"]["aliases"]
    assert "寶鐘瑪琳" not in meta["songs"]["m0002"]["aliases"]
    assert meta["songs"]["m0002"]["artist"] == "寶鐘瑪琳"
    assert meta["songs"]["m0002"]["audio_duration_s"] == pytest.approx(5.22, abs=0.05)

    with zipfile.ZipFile(chart_zip) as zf:
        assert zf.read("m0002_expert.json") == chart_payload
        rows = list(csv.DictReader(io.StringIO(zf.read("catalog.csv").decode("utf-8-sig"))))
    assert rows[0]["title_en"] == "Dead Ma\u2019am\u2019s Chest"
    assert rows[0]["artist"] == "寶鐘瑪琳"
    assert "Dead Ma'am's Chest" in rows[0]["aliases"]

    # Audio anomaly flag triggers when a chart ends way past MP3 length.
    bad_zip = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("m0002_expert.json", json.dumps({"notes": [{"id": "n0", "type": "tap", "timeMs": 60000, "lane": 2}]}))
    bad_audit = audit_charts_against_audio(bad_zip, meta)
    assert len(bad_audit["anomalies"]) == 1


def test_jacket_matcher_and_song_catalog_fusion(tmp_path: Path) -> None:
    mini = _build_mini_archive(tmp_path / "arch")
    out_dir = tmp_path / "derived"
    sync_all(archive_root=mini, output_dir=out_dir)

    idx = JacketIndex.load(out_dir / "holodori_jackets.npz")
    assert idx is not None

    # Build a synthetic 1600x720 song_select frame displaying m0002 jacket on right with occluded overlays.
    frame = np.full((720, 1600, 3), 24, dtype=np.uint8)
    j2_rgb = np.asarray(Image.open(mini / "out" / "images" / "jacket" / "img_music_jacket_m0002.png").convert("RGB"))
    j2_bgr = j2_rgb[:, :, ::-1]
    h, w = frame.shape[:2]
    side = int(round(0.542 * h))
    y0 = int(round(0.162 * h))
    x1 = int(round(w - 0.212 * h))
    x0 = x1 - side
    j2_scaled = np.asarray(Image.fromarray(j2_bgr).resize((side, side), Image.Resampling.BILINEAR))
    frame[y0 : y0 + side, x0:x1] = j2_scaled
    # Stamp heavy white grade/high-score occlusion in the bottom-left quadrant & zoom in top-right.
    frame[y0 + side // 2 : y0 + side, x0 : x0 + side // 2] = (240, 240, 240)
    frame[y0 : y0 + side // 6, x1 - side // 6 : x1] = (255, 255, 255)

    match = idx.recognize_frame(frame, screen_state="song_select")
    assert match is not None and match.song_id == "m0002" and not match.is_ambiguous

    # Duplicate jacket m0001 / m9999 must report ambiguity when both exist in allowed_ids.
    j1_bgr = np.asarray(Image.open(mini / "out" / "images" / "jacket" / "img_music_jacket_m0001.png").convert("RGB"))[:, :, ::-1]
    res_frame = np.full((720, 1600, 3), 24, dtype=np.uint8)
    rs = int(round(0.160 * h))
    ry0 = int(round(0.790 * h))
    rx0 = int(round(0.5 * w - 0.745 * h))
    res_frame[ry0 : ry0 + rs, rx0 : rx0 + rs] = np.asarray(Image.fromarray(j1_bgr).resize((rs, rs)))
    dup_match = idx.recognize_frame(res_frame, screen_state="result", allowed_ids={"m0001", "m9999"})
    assert dup_match is not None and dup_match.is_ambiguous
    assert set(dup_match.ambiguous_ids) == {"m0001", "m9999"}

    # Catalog fusion: multi-song song_select list disambiguated cleanly by jacket.
    charts_dir = tmp_path / "charts" / "holodori"
    charts_dir.mkdir(parents=True)
    for sid in ("m0001", "m0002"):
        (charts_dir / f"{sid}_expert.json").write_text("{}", encoding="utf-8")
    (charts_dir / "catalog.csv").write_text(
        "song_id,title_ja,title_en,aliases,artist,expert_level\n"
        "m0001,Shiny Smily Story (2022 ver.),Shiny Smily Story (2022 ver.),Shiny Smily Story (2022 ver.),時乃空,22\n"
        "m0002,幽霊船戦,Dead Ma’am’s Chest,幽霊船戦|Dead Ma'am's Chest,寶鐘瑪琳,29\n",
        encoding="utf-8",
    )
    catalog = SongCatalog.load(ChartRepository(tmp_path / "charts"), GameId.HOLODORI)
    assert catalog.get("m0002", "expert").label == "EXPERT 29 · 幽霊船戦 / Dead Ma’am’s Chest · 寶鐘瑪琳 · m0002"
    sid, src = catalog.recognize_song_with_frame(
        ["Shiny Smily Story (2022 ver.)", "Dead Ma'am's Chest"],
        frame,
        screen_state="song_select",
        jacket_index=idx,
    )
    assert (sid, src) == ("m0002", "jacket")

    # Conflicting highlighted OCR & jacket on song_select must raise explicit mismatch error.
    with pytest.raises(ValueError, match="不一致"):
        catalog.recognize_song_with_frame(
            [("Shiny Smily Story (2022 ver.)", (260, 340, 300, 36))],
            frame,
            screen_state="song_select",
            jacket_index=idx,
        )


def test_english_team_confirm_and_identify_with_jacket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    entries = [
        ("Dead Ma'am's Chest", (120, 20, 320, 30)),
        ("EXPERT", (460, 20, 90, 28)),
        ("Leader", (60, 120, 80, 26)),
        ("Unit Score", (1100, 520, 130, 28)),
        ("Confirm", (1210, 635, 110, 34)),
    ]
    assert parse_live_result(entries).state == "team_confirm"
    assert find_modal_button(entries, ("决定", "CONFIRM")) == (1265, 652)

    mini = _build_mini_archive(tmp_path / "arch")
    out_dir = tmp_path / "derived"
    sync_all(archive_root=mini, output_dir=out_dir)
    idx = JacketIndex.load(out_dir / "holodori_jackets.npz")

    charts_dir = tmp_path / "charts" / "holodori"
    charts_dir.mkdir(parents=True)
    (charts_dir / "m0002_expert.json").write_text(json.dumps([{"type": "tap", "timeMs": 500, "lane": 2}]), encoding="utf-8")
    (charts_dir / "catalog.csv").write_text(
        "song_id,title_ja,title_en,aliases,artist,expert_level\n"
        "m0002,幽霊船戦,Dead Ma’am’s Chest,幽霊船戦|Dead Ma'am's Chest,寶鐘瑪琳,29\n",
        encoding="utf-8",
    )

    frame = np.full((720, 1600, 3), 24, dtype=np.uint8)
    j2_bgr = np.asarray(Image.open(mini / "out" / "images" / "jacket" / "img_music_jacket_m0002.png").convert("RGB"))[:, :, ::-1]
    side = int(round(0.542 * 720))
    frame[int(round(0.162 * 720)) : int(round(0.162 * 720)) + side, int(round(1600 - 0.212 * 720)) - side : int(round(1600 - 0.212 * 720))] = np.asarray(
        Image.fromarray(j2_bgr).resize((side, side))
    )

    monkeypatch.setattr("maarhythm.rhythm.song_catalog.JacketIndex.load", classmethod(lambda cls, path=None: idx))
    monkeypatch.setattr("maarhythm.maa_plugins.rhythm_plugins.grab_controller_frame", lambda ctrl: frame)
    monkeypatch.setattr("maarhythm.maa_plugins.rhythm_plugins.extract_ocr_entries", lambda ctx, img: [("EXPERT 29", (1280, 620, 80, 30))])
    ctx = SimpleNamespace(tasker=SimpleNamespace(controller=object(), stopping=False))
    argv = CustomAction.RunArg(custom_action_param=json.dumps({"game": "holodori", "charts_dir": str(tmp_path / "charts")}))
    assert IdentifyLiveSongAction().run(ctx, argv) is True
    out = capsys.readouterr().out
    assert "success: 识别到：" in out and "m0002" in out and "曲绘视觉" in out


def test_detect_highway_state_multi_skin_and_negative_guards() -> None:
    spec = get_highway_spec(GameId.HOLODORI)
    h, w = 180, 320

    # Pink character lane + gold character header + green life gauge + pause circle -> active!
    pink_skin = np.full((h, w, 3), (45, 22, 26), dtype=np.uint8)
    pink_skin[int(0.03 * h) : int(0.11 * h), int(0.935 * w) : int(0.99 * w)] = (230, 235, 235)
    pink_skin[int(0.04 * h) : int(0.13 * h), int(0.09 * w) : int(0.36 * w)] = (70, 200, 240)
    pink_skin[int(0.04 * h) : int(0.11 * h), int(0.76 * w) : int(0.92 * w)] = (145, 225, 110)
    jy0, jy1 = int((spec.y_judg_frac - 0.025) * h), int((spec.y_judg_frac + 0.025) * h)
    hw = int(0.80 * min(0.49 * w, spec.hw_judg_h_frac * h))
    jx0, jx1 = w // 2 - hw, w // 2 + hw
    pink_skin[jy0:jy1, jx0:jx1] = (95, 72, 144)  # pink/crimson translucent interior
    pink_skin[jy0, jx0:jx1] = (170, 130, 245)     # bright pink rim
    pink_skin[jy1 - 1, jx0:jx1] = (170, 130, 245)
    assert detect_highway_state(pink_skin, spec) == "active"

    # Full-width white transition wipe must remain inactive.
    white_wipe = np.full((h, w, 3), 245, dtype=np.uint8)
    assert detect_highway_state(white_wipe, spec) == "inactive"

    # Lavender/purple solid title banner must remain inactive.
    banner = np.full((h, w, 3), (30, 20, 45), dtype=np.uint8)
    banner[jy0:jy1, :] = (210, 150, 210)
    assert detect_highway_state(banner, spec) == "inactive"

    # 20:9 wide aspect (400x180) live frame with bright white wide-note flash and green LIFE stays active,
    # while a dimmed No Life modal (empty LIFE, darkened pause, white modal boxes) detects "no_life".
    hw_w, hh_h = 400, 180
    wide_live = np.full((hh_h, hw_w, 3), (70, 25, 20), dtype=np.uint8)
    wide_live[int(0.03 * hh_h) : int(0.11 * hh_h), int(0.895 * hw_w) : int(0.93 * hw_w)] = (238, 242, 245)
    wide_live[int(0.04 * hh_h) : int(0.13 * hh_h), int(0.09 * hw_w) : int(0.36 * hw_w)] = (235, 190, 50)
    wide_live[int(0.04 * hh_h) : int(0.11 * hh_h), int(0.76 * hw_w) : int(0.89 * hw_w)] = (145, 225, 100)
    wide_live[int(0.66 * hh_h) : int(0.72 * hh_h), int(0.28 * hw_w) : int(0.72 * hw_w)] = (215, 215, 215)
    wide_live[int(0.42 * hh_h) : int(0.49 * hh_h), int(0.38 * hw_w) : int(0.62 * hw_w)] = (210, 210, 210)
    w_jy0, w_jy1 = int((spec.y_judg_frac - 0.025) * hh_h), int((spec.y_judg_frac + 0.025) * hh_h)
    w_hw = int(0.80 * min(0.49 * hw_w, spec.hw_judg_h_frac * hh_h))
    wide_live[w_jy0:w_jy1, hw_w // 2 - w_hw : hw_w // 2 + w_hw] = (140, 125, 65)
    wide_live[w_jy0, hw_w // 2 - w_hw : hw_w // 2 + w_hw] = (240, 220, 110)
    assert detect_highway_state(wide_live, spec) == "active"

    modal_no_life = np.full((hh_h, hw_w, 3), (70, 30, 22), dtype=np.uint8)
    modal_no_life[int(0.68 * hh_h) : int(0.72 * hh_h), int(0.28 * hw_w) : int(0.70 * hw_w)] = (225, 225, 225)
    modal_no_life[int(0.42 * hh_h) : int(0.48 * hh_h), int(0.38 * hw_w) : int(0.60 * hw_w)] = (220, 220, 220)
    assert detect_highway_state(modal_no_life, spec) == "no_life"


def test_detect_fast_slow_badge_under_cyan_hit_beam() -> None:
    h, w = 180, 320
    frame = np.full((h, w, 3), (24, 16, 18), dtype=np.uint8)
    frame[int(0.03 * h) : int(0.11 * h), int(0.935 * w) : int(0.99 * w)] = (245, 245, 245)
    frame[int(0.04 * h) : int(0.13 * h), int(0.09 * w) : int(0.36 * w)] = (230, 175, 45)
    jy0, jy1 = int((0.803 - 0.03) * h), int((0.803 + 0.03) * h)
    frame[jy0:jy1, 40 : w - 40] = (235, 220, 40)

    cx = w // 2
    # Surround pill band with cyan hit-beam glow while placing a compact orange Slow pill at y=0.66h..0.70h.
    frame[int(0.60 * h) : int(0.71 * h), cx - 20 : cx + 20] = (240, 190, 60)
    frame[int(0.655 * h) : int(0.70 * h), cx - 10 : cx + 10] = (45, 130, 245)
    frame[int(0.665 * h) : int(0.690 * h), cx - 6 : cx + 6] = (242, 242, 242)

    assert detect_fast_slow_badge(frame, GameId.HOLODORI, require_active_highway=True) == "slow"


@pytest.mark.skipif(not ARCHIVE_ROOT.is_dir(), reason="Local E:\\holodori-archive not available")
def test_real_archive_live_skins_and_debug_screenshots() -> None:
    spec = get_highway_spec(GameId.HOLODORI)
    tips_dir = ARCHIVE_ROOT / "out" / "images" / "tips"

    # Official live screenshots across skins, headers, key beams, and FAST/SLOW tips must detect active.
    for name in (
        "img_ui_tips-hint-live_option_detail_fast_slow_display-001_lang-chs.png",
        "img_ui_tips-hint-live_option_skin_lane-001_lang-chs.png",
        "img_ui_tips-hint-live_option_skin_header-001_lang-chs.png",
        "img_ui_tips-hint-live_option_detail_key_beam-001_lang-chs.png",
        "img_ui_tips_live-note-001-pc_lang-chs.png",
    ):
        im = Image.open(tips_dir / name).convert("RGB")
        bgr180 = np.asarray(im.resize((320, 180), Image.Resampling.BILINEAR))[:, :, ::-1].copy()
        assert detect_highway_state(bgr180, spec) == "active", name

    # Background selection modal overlay is NOT active gameplay.
    modal_im = Image.open(tips_dir / "img_ui_tips-hint-live_option_detail_background_mode_setting-001_lang-chs.png").convert("RGB")
    assert detect_highway_state(np.asarray(modal_im.resize((320, 180)))[:, :, ::-1].copy(), spec) == "inactive"

    # Official Slow pill tip must resolve to 'slow' even with blue tap burst behind it.
    fs_im = Image.open(tips_dir / "img_ui_tips-hint-live_option_detail_fast_slow_display-001_lang-chs.png").convert("RGB")
    fs_bgr = np.asarray(fs_im.resize((320, 180), Image.Resampling.BILINEAR))[:, :, ::-1].copy()
    assert detect_fast_slow_badge(fs_bgr, GameId.HOLODORI, require_active_highway=True) == "slow"

    # All 3 official note skins on both default-01 and pink 00001 lane skins at 180p.
    skin_dir = ARCHIVE_ROOT / "out" / "images" / "live_skin"
    bg = Image.open(skin_dir / "img_live_skin_bg_default-01.png").convert("RGBA").resize((1280, 720))
    tf720 = HighwayTransform(1280, 720, spec)
    det = VisionNoteDetector(HighwayTransform(320, 180, spec), min_note_u_width=0.94 / 12)
    for lane_skin in ("default-01", "00001"):
        lane_main = Image.open(skin_dir / f"img_live_skin_lane_main_{lane_skin}.png").convert("RGBA").resize((1280, 720))
        empty = np.asarray(Image.alpha_composite(bg, lane_main).convert("RGB").resize((320, 180)))[:, :, ::-1].copy()
        assert det.detect(empty)[0] == []
        for note_skin in ("default-01", "default-02", "default-03"):
            canvas = Image.alpha_composite(bg, lane_main)
            y_px = int(0.52 * 720)
            hw = tf720.half_width_at_y(y_px)
            lane_w = int(round((2 * hw) / 6))
            note_h = int(round(lane_w * 0.24))
            for kind, lane_idx in (("normal", 0), ("flick", 2), ("critical", 3), ("long", 5)):
                sp = Image.open(skin_dir / f"img_live_skin_note_detail_{note_skin}-{kind}.png").convert("RGBA")
                sp = sp.crop(sp.getbbox()).resize((max(16, lane_w - 6), max(10, note_h)), Image.Resampling.BILINEAR)
                cx = int(round(640 - hw + (lane_idx + 0.5) * (2 * hw / 6)))
                canvas.alpha_composite(sp, (cx - sp.width // 2, y_px - sp.height // 2))
            bgr180 = np.asarray(canvas.convert("RGB").resize((320, 180), Image.Resampling.BILINEAR))[:, :, ::-1].copy()
            bars, _ = det.detect(bgr180)
            kinds = [b.kind for b in sorted(bars, key=lambda x: x.u_center)]
            assert kinds == [VisionNoteKind.TAP, VisionNoteKind.FLICK, VisionNoteKind.CRITICAL, VisionNoteKind.HOLD_HEAD], (
                lane_skin,
                note_skin,
                kinds,
            )

    # Real device screenshots must match bundled jacket index accurately.
    idx = JacketIndex.load()
    assert idx is not None
    expected_frames = [
        (ROOT / "debug" / "device" / "chart_select_trial6.png", "song_select", "m0303"),
        (ROOT / "debug" / "device" / "chart_after_clear.png", "result", "m0303"),
        (ROOT / "debug" / "m0349_ss1.png", "song_select", "m0304"),
    ]
    for path, state, expected_sid in expected_frames:
        if path.is_file():
            bgr = np.asarray(Image.open(path).convert("RGB"))[:, :, ::-1].copy()
            match = idx.recognize_frame(bgr, screen_state=state)
            assert match is not None and match.song_id == expected_sid, path


def test_locate_song_list_row_handles_split_and_fuzzy_ocr(tmp_path: Path) -> None:
    charts_dir = tmp_path / "charts" / "holodori"
    charts_dir.mkdir(parents=True)
    for sid in ("m0302", "m0350"):
        (charts_dir / f"{sid}_expert.json").write_text("{}", encoding="utf-8")
    (charts_dir / "catalog.csv").write_text(
        "song_id,title_ja,title_en,aliases,artist,expert_level\n"
        "m0302,幽霊船戦,Dead Ma’am’s Chest,幽霊船戦|Dead Ma'am's Chest,寶鐘瑪琳,29\n"
        "m0350,リーサルドーズ・パラノイド,Lethal Dose Paranoid,リーサルドーズ・パラノイド|Lethal Dose Paranoid,拉普拉斯．暗黑,29\n",
        encoding="utf-8",
    )
    catalog = SongCatalog.load(ChartRepository(tmp_path / "charts"), GameId.HOLODORI)
    entries = [
        ("Dead Ma’", (520, 48, 160, 42)),
        ("am’ s Chest", (690, 52, 190, 42)),
        ("Lethal Dose Parano1d", (560, 215, 360, 42)),
    ]
    assert catalog.locate_song_list_row(entries, "m0302", (1080, 2400)) is not None
    assert catalog.locate_song_list_row(entries, "m0350", (1080, 2400)) == (740, 236)
