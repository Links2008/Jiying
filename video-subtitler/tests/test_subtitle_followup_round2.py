"""编辑字幕和预览文件的完整性回归，所有媒体均为现场生成。"""
from pathlib import Path

import pytest

from app.core.config import Config
from app.core.errors import AppError, Codes
from app.services import renderer
from app.services.subtitler import read_srt, to_srt, validate_srt
from app.services.transcriber import Segment


@pytest.mark.parametrize("prefix", ["\n", "\r\n", " \n", "\ufeff\n"])
def test_accepted_leading_blank_line_keeps_the_first_caption(tmp_path, prefix):
    expected = [Segment(0, 2, "首条不能遗漏。"), Segment(3, 4, "Second caption.")]
    body = prefix + to_srt(expected)
    validate_srt(body)
    subtitle = tmp_path / "edited.srt"
    subtitle.write_text(body, encoding="utf-8")
    assert read_srt(subtitle) == expected


def test_positioned_burn_preflight_failure_removes_temporary_caption(tmp_path):
    subtitle = tmp_path / "edited.srt"
    subtitle.write_text(to_srt([Segment(0, 2, "Caption.")]), encoding="utf-8")
    with pytest.raises(AppError) as error:
        renderer.burn(Config({}), tmp_path / "source.mp4", subtitle,
                      tmp_path / "output.mp4", font_name="Arial",
                      vertical_offset=20, color="invalid")
    assert error.value.code == Codes.CFG_INVALID
    assert sorted(path.name for path in tmp_path.iterdir()) == ["edited.srt"]


def test_positioned_burn_does_not_overwrite_an_existing_ass_file(tmp_path, monkeypatch):
    subtitle = tmp_path / "edited.srt"
    subtitle.write_text(to_srt([Segment(0, 2, "Caption.")]), encoding="utf-8")
    existing = tmp_path / "output.position.ass"
    existing.write_bytes(b"previous user document")
    monkeypatch.setattr(renderer, "pick_encoder", lambda _: "libx264")
    monkeypatch.setattr(renderer, "audio_args", lambda *_: [])
    monkeypatch.setattr(renderer, "_run", lambda *args, **kwargs: None)
    renderer.burn(Config({}), tmp_path / "source.mp4", subtitle,
                  tmp_path / "output.mp4", font_name="Arial", vertical_offset=20)
    assert existing.read_bytes() == b"previous user document"


@pytest.mark.parametrize("failure", [False, True])
def test_preview_publishes_only_complete_image_and_cleans_attachments(tmp_path, monkeypatch, failure):
    image = tmp_path / "preview.png"
    image.write_bytes(b"previous complete image")

    def render(args, **kwargs):
        Path(args[-1]).write_bytes(b"half rendered image")
        if failure:
            raise AppError(Codes.RENDER_FAILED, "模拟预览写入失败")
        Path(args[-1]).write_bytes(b"new complete image")

    monkeypatch.setattr(renderer, "_run", render)
    if failure:
        with pytest.raises(AppError):
            renderer.render_preview_png(Config({}), "原文\nTranslation.", "Arial", 18,
                                        "bottom", image, vertical_offset=20)
        assert image.read_bytes() == b"previous complete image"
    else:
        renderer.render_preview_png(Config({}), "原文\nTranslation.", "Arial", 18,
                                    "bottom", image, vertical_offset=20)
        assert image.read_bytes() == b"new complete image"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["preview.png"]


@pytest.mark.parametrize("offset", [0, 20])
def test_real_preview_is_complete_and_has_no_leftover_subtitles(tmp_path, offset):
    import os
    import struct

    ffmpeg = os.environ.get("JIYING_TEST_FFMPEG")
    if not ffmpeg:
        pytest.skip("需要显式指定真实 FFmpeg")
    image = tmp_path / "preview.png"
    renderer.render_preview_png(Config({"paths": {"ffmpeg": ffmpeg}}),
                                "First line.\nSecond line.", "DejaVu Sans", 18,
                                "bottom", image, vertical_offset=offset)
    body = image.read_bytes()
    assert body[:8] == b"\x89PNG\r\n\x1a\n"
    assert struct.unpack(">II", body[16:24]) == (640, 360)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["preview.png"]


def test_real_bilingual_preview_has_one_adjustable_background(tmp_path):
    import os
    import subprocess

    ffmpeg = os.environ.get("JIYING_TEST_FFMPEG")
    if not ffmpeg:
        pytest.skip("需要显式指定真实 FFmpeg")
    config = Config({"paths": {"ffmpeg": ffmpeg}})

    def frame(opacity, color="black"):
        image = renderer.render_preview_png(config, "中文字幕示例\nEnglish subtitle sample", "Noto Sans CJK SC",
            23, "bottom", tmp_path / f"{opacity}.png", outline=0, bilingual_order="zh_first",
            bilingual_bottom_size=17, background_opacity=opacity, background_color=color)
        return subprocess.check_output([ffmpeg, "-v", "error", "-i", str(image),
            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"], timeout=15)

    plain, medium, opaque = map(frame, (0, 45, 100))
    rows = [y for y in range(360) if max(plain[y * 640:(y + 1) * 640]) > 190]
    upper, lower = max(zip(rows, rows[1:]), key=lambda interval: interval[1] - interval[0])
    assert lower - upper >= 2
    between_lines = (upper + lower) // 2 * 640 + 320
    # 公共底板覆盖两行之间，画面边缘保持原样。
    assert opaque[between_lines] < medium[between_lines] < plain[between_lines]
    assert opaque[:640 * 80] == medium[:640 * 80] == plain[:640 * 80]
    pale, white = (frame(opacity, "white") for opacity in (45, 100))
    assert plain[between_lines] < pale[between_lines] < white[between_lines]

    changed = [(i % 640, i // 640) for i, (a, b) in enumerate(zip(plain, opaque)) if a - b > 12]
    left, right = min(p[0] for p in changed), max(p[0] for p in changed)
    top, bottom = min(p[1] for p in changed), max(p[1] for p in changed)
    center = (left + right) // 2
    for x, y in ((left, top), (right, top), (left, bottom), (right, bottom)):
        at = y * 640 + x
        assert plain[at] - opaque[at] <= 12, "圆角的外角应保持背景画面"
    assert plain[(top + 3) * 640 + center] - opaque[(top + 3) * 640 + center] > 12

@pytest.mark.parametrize("person_notes", [False, True])
def test_preview_pair_interpolates_to_the_actual_subtitle_background(tmp_path, person_notes):
    import os
    from PIL import Image, ImageChops

    ffmpeg = os.environ.get("JIYING_TEST_FFMPEG")
    if not ffmpeg:
        pytest.skip("需要显式指定真实 FFmpeg")
    args = (Config({"paths": {"ffmpeg": ffmpeg}}), "中文字幕示例\nEnglish subtitle sample",
            "Noto Sans CJK SC", 23, "bottom")
    style = dict(bilingual_order="zh_first", bilingual_bottom_size=17, bilingual_bottom_color="#FFD54F",
                 person_notes=person_notes, vertical_offset=-12)
    pair = renderer.render_preview_png(*args, tmp_path / "pair.png", **style, background_pair=True)
    reference = renderer.render_preview_png(*args, tmp_path / "reference.png", **style, background_opacity=57)
    with Image.open(pair) as image, Image.open(reference) as exact:
        assert image.size == (1280, 360)
        plain = image.crop((0, 0, 640, 360)).convert("RGB")
        solid = image.crop((640, 0, 1280, 360)).convert("RGB")
        assert ImageChops.difference(plain, solid).getbbox() is not None
        blended = Image.blend(plain, solid, .57)
        assert max(high for _, high in ImageChops.difference(blended, exact.convert("RGB")).getextrema()) <= 4


def test_preview_pair_uses_one_cache_entry_for_all_opacities(monkeypatch):
    from api_test_support import route_endpoint
    from app.api import server

    preview = route_endpoint(server.create_app(), "/api/v1/preview/subtitle", "GET")
    calls = []

    def render(_config, _text, _font, _size, _pos, path, **options):
        calls.append(options)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"mocked-preview")

    monkeypatch.setattr(renderer, "render_preview_png", render)
    response = [preview(bilingual_order="zh_first", bilingual_bottom_size=17, bilingual_bottom_color="",
                        subtitle_background_opacity=opacity, background_pair=True)
                for opacity in (0, 1, 57, 100)]
    assert len({result.path for result in response}) == 1
    assert len(calls) == 1 and calls[0]["background_pair"] is True
    exact = preview(bilingual_order="zh_first", bilingual_bottom_size=17, bilingual_bottom_color="",
                    subtitle_background_opacity=57)
    assert exact.path != response[0].path and calls[1]["background_opacity"] == 57
    white = preview(bilingual_order="zh_first", bilingual_bottom_size=17, bilingual_bottom_color="",
                    subtitle_background_opacity=57, subtitle_background_color="white", background_pair=True)
    assert white.path != response[0].path and calls[-1]["background_color"] == "white"


def test_full_matte_opacity_still_passes_light_after_editing(tmp_path):
    from app.services.ass_composer import compose_person_notes, refresh_edited_plates
    from app.services.ass_document import parse_ass
    from app.services.transcriber import Segment

    source = compose_person_notes([Segment(0, 2, "Readable foreground")], [], tmp_path / "main.ass",
                                  font_name="Arial", background_opacity=100)
    first, _, lettering = parse_ass(source.read_text(encoding="utf-8"))
    assert r"\1a&H1F&" in first.text
    assert lettering.style == "MainDialogue" and r"\1a" not in lettering.text
    source.write_text(source.read_text(encoding="utf-8").replace("Readable foreground", "Edited foreground"),
                      encoding="utf-8")
    refreshed = refresh_edited_plates(source, tmp_path / "edited.ass")
    assert r"\1a&H1F&" in parse_ass(refreshed.read_text(encoding="utf-8"))[0].text


def test_real_positioned_burn_preserves_literal_braces_and_backslash_commands(tmp_path):
    import os
    import subprocess

    ffmpeg = os.environ.get("JIYING_TEST_FFMPEG")
    if not ffmpeg:
        pytest.skip("需要显式指定真实 FFmpeg")
    subtitle = tmp_path / "literal.srt"
    subtitle.write_text(to_srt([Segment(0, 2, r"Literal {name}, C:\new \N \n \h.")]),
                        encoding="utf-8")
    actual = renderer._write_positioned_ass(subtitle, tmp_path / "actual.ass", "middle", 20)
    reference = tmp_path / "reference.ass"
    header = actual.read_text(encoding="utf-8").split("Dialogue: ")[0]
    # 明确写出 libass 的字面量规则，再让真实渲染器比较可见像素。
    reference.write_text(header + r"Dialogue: 0,0:00:00.00,0:00:02.00,Default,,0,0,0,,"
                         r"{\an5\pos(192,160)}Literal \{name\}, C:\{}new \{}N \{}n \{}h." + "\n",
                         encoding="utf-8")

    def pixels(path):
        return subprocess.check_output([ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                                        "color=black:s=640x360:d=1", "-vf",
                                        renderer._subtitle_filter(path, "DejaVu Sans"),
                                        "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"])

    expected = pixels(reference)
    assert len(expected) == 640 * 360 and sum(value > 100 for value in expected) > 100
    assert pixels(actual) == expected


@pytest.mark.parametrize("position", ["top", "middle", "bottom"])
@pytest.mark.parametrize("person_notes", [False, True])
def test_real_preview_one_step_moves_caption_without_resizing(tmp_path, position, person_notes):
    import os
    import subprocess

    ffmpeg = os.environ.get("JIYING_TEST_FFMPEG")
    if not ffmpeg:
        pytest.skip("需要显式指定真实 FFmpeg")
    config = Config({"paths": {"ffmpeg": ffmpeg}})

    def caption(offset):
        image = renderer.render_preview_png(
            config, "Sample ABC xyz\nSecond line", "Arial", 18, position,
            tmp_path / f"preview-{offset}.png", outline=2,
            vertical_offset=offset, horizontal_offset=offset, person_notes=person_notes)
        pixels = subprocess.check_output([ffmpeg, "-v", "error", "-i", str(image),
            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"], timeout=15)
        # 中间区域只有对白；同时取白字和深色描边像素。
        ink = {(x, y) for y in range(360) for x in range(210, 425)
               if pixels[640 * y + x] > 170 or pixels[640 * y + x] < 20}
        assert len(ink) > 200
        xs, ys = zip(*ink)
        return (min(xs), min(ys), max(xs), max(ys)), len(ink)

    before, ink_before = caption(0)
    after, ink_after = caption(1)
    assert all(abs((b - a) - 1) <= 1 for a, b in zip(before, after)), (before, after)
    assert abs(ink_before - ink_after) < ink_before * .04
