"""将 NotoSansCJKsc-Regular.otf 按水平字幕场景精简瘦身（遵循 SIL OFL 1.1 许可）。

保留范围（确保简繁中、英、日、俄、欧语与标点符号零缺字）：
- 全部 20,976 个 Unicode CJK 统一汉字（U+4E00..U+9FFF，涵盖全部常用与生僻简体/繁体/日文汉字）
- 全部基础拉丁、拉丁扩展、希腊、西里尔（俄语）、音标（U+0000..U+052F）
- 全部通用标点、货币、箭头、数学、几何与常用符号（U+1E00..U+2BFF）
- 全部 CJK 标点、日文平假名/片假名、注音、带圈字符与单位（U+3000..U+312F, U+3200..U+33FF）
- 全部 CJK 兼容表意文字与全角/半角形式（U+F900..U+FAFF, U+FE10..U+FE6F, U+FF00..U+FFEF）

移除范围（横排中文字幕兜底永不需要、且 Windows 原生字体可兜底）：
- 11,172 个韩文音节（Windows 10/11 原生 Malgun Gothic 渲染）
- CJK Ext A/B 罕见古籍字符
- 竖排排版表（vhea/vmtx/VORG）与 `locl` 重复的 4 套日/韩/港/台同字异形表
"""
from __future__ import annotations

import argparse
from pathlib import Path

from fontTools.subset import Options, Subsetter
from fontTools.ttLib import TTFont


def collect_keep_codepoints(cmap: dict[int, str]) -> set[int]:
    keep: set[int] = set()
    for cp in cmap:
        if (
            0x0000 <= cp <= 0x052F
            or 0x1E00 <= cp <= 0x2BFF
            or 0x3000 <= cp <= 0x312F
            or 0x3200 <= cp <= 0x33FF
            or 0x4E00 <= cp <= 0x9FFF
            or 0xF900 <= cp <= 0xFAFF
            or 0xFE10 <= cp <= 0xFE6F
            or 0xFF00 <= cp <= 0xFFEF
        ):
            keep.add(cp)
    return keep


def slim_font(source: Path, target: Path) -> tuple[int, int, int]:
    orig_size = source.stat().st_size
    font = TTFont(str(source))
    cmap = font.getBestCmap() or {}
    keep = collect_keep_codepoints(cmap)

    opts = Options()
    opts.layout_features = ["kern", "liga", "ccmp"]
    opts.drop_tables += ["vhea", "vmtx", "VORG"]
    opts.desubroutinize = False
    opts.notdef_outline = True
    opts.name_IDs = ["*"]
    opts.name_languages = ["*"]

    subsetter = Subsetter(options=opts)
    subsetter.populate(unicodes=keep)
    subsetter.subset(font)

    tmp = target.with_suffix(target.suffix + ".tmp")
    font.save(str(tmp))
    tmp.replace(target)
    return orig_size, target.stat().st_size, len(font.getGlyphOrder())


def main() -> None:
    parser = argparse.ArgumentParser(description="精简 NotoSansCJKsc-Regular.otf 兜底字体体积")
    parser.add_argument("source", type=Path, help="源 OTF 字体路径")
    parser.add_argument("target", type=Path, nargs="?", help="输出路径（默认原地替换）")
    args = parser.parse_args()
    target = args.target or args.source
    orig, new, glyphs = slim_font(args.source, target)
    saved = orig - new
    print(
        f"字体精简完成：{orig / 1048576:.2f} MB -> {new / 1048576:.2f} MB "
        f"(节省 {saved / 1048576:.2f} MB, -{saved / orig * 100:.1f}%, 保留 {glyphs} 字形)"
    )


if __name__ == "__main__":
    main()
