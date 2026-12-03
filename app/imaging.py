"""ZIP 解包、PNG 缩图与样张排版。

所有文件路径都按“不可信输入”处理：ZIP 成员做 zip-slip 校验，
输出目录由调用方在任务目录内指定。
"""

from __future__ import annotations

import math
import os
import re
import shutil
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from PIL import Image, ImageDraw, ImageFont

# ---------------------------------------------------------------------------
# 排序：按册名 / 页名自然排序（支持阿拉伯数字与常见中文数字）
# ---------------------------------------------------------------------------

_CN_DIGIT = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_NUM_RUN = re.compile(r"[零〇一二两三四五六七八九十百千]+")
_TOKEN_RE = re.compile(r"\d+|[零〇一二两三四五六七八九十百千]+|[^\d零〇一二两三四五六七八九十百千]+")


def chinese_number_to_int(token: str) -> int | None:
    """把 ``十一`` / ``二十`` / ``二十三`` / ``一百零五`` 之类转成整数。

    无法解析时返回 ``None``（调用方按普通文本处理）。
    """
    if not token:
        return None
    total = 0
    section = 0
    digit = 0
    saw_unit = False
    for ch in token:
        if ch in _CN_DIGIT:
            digit = _CN_DIGIT[ch]
        elif ch == "十":
            section += (digit or 1) * 10
            digit = 0
            saw_unit = True
        elif ch == "百":
            section += (digit or 1) * 100
            digit = 0
            saw_unit = True
        elif ch == "千":
            total += (section + digit) * 1000
            section = 0
            digit = 0
            saw_unit = True
        else:
            return None
    value = total + section + digit
    return value if (saw_unit or token in _CN_DIGIT) else None


def natural_key(text: str) -> list[tuple[int, Any]]:
    """自然排序键。

    数字段（阿拉伯或中文数字）按整数比较，普通文本段按小写字符串比较；
    用首元素标签区分类型，避免 int 与 str 直接比较。
    """
    key: list[tuple[int, Any]] = []
    for token in _TOKEN_RE.findall(str(text)):
        if token.isdigit():
            key.append((0, int(token)))
        elif _CN_NUM_RUN.fullmatch(token):
            cn = chinese_number_to_int(token)
            if cn is not None:
                key.append((0, cn))
            else:
                key.append((1, token.lower()))
        else:
            key.append((1, token.lower()))
    return key


def natural_sorted(items: Iterable[str]) -> list[str]:
    return sorted(items, key=natural_key)


# ---------------------------------------------------------------------------
# 字体（Docker 镜像安装 fonts-noto-cjk；本地可用 PROOFSHEET_FONT 指定）
# ---------------------------------------------------------------------------

_FONT_REGULAR_CANDIDATES = [
    os.environ.get("PROOFSHEET_FONT", ""),
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.otf",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
_FONT_BOLD_CANDIDATES = [
    os.environ.get("PROOFSHEET_FONT_BOLD", ""),
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Bold.otf",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
_font_cache: dict[tuple[int, bool], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


def _font_candidates(bold: bool) -> list[str]:
    """候选字体去重；粗体专用字体找不到时回退到常规 CJK 字体。

    这样在只装了一款中文字体（或仅通过 PROOFSHEET_FONT 指定）的环境里，
    册名标题也不会落到不含中文字形的 DejaVu 而出现豆腐块。
    """
    ordered = list(_FONT_BOLD_CANDIDATES if bold else _FONT_REGULAR_CANDIDATES)
    if bold:
        ordered.extend(_FONT_REGULAR_CANDIDATES)
    seen: set[str] = set()
    result: list[str] = []
    for path in ordered:
        if path and path not in seen:
            seen.add(path)
            result.append(path)
    return result


def load_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    cache_key = (size, bold)
    cached = _font_cache.get(cache_key)
    if cached is not None:
        return cached
    font: ImageFont.ImageFont = ImageFont.load_default()
    for path in _font_candidates(bold):
        if Path(path).is_file():
            try:
                font = ImageFont.truetype(path, size)
                break
            except OSError:
                continue
    _font_cache[cache_key] = font
    return font


# ---------------------------------------------------------------------------
# ZIP 安全解包与页面发现
# ---------------------------------------------------------------------------

def _is_within(base: Path, target: Path) -> bool:
    base_resolved = base.resolve()
    target_resolved = target.resolve()
    return target_resolved == base_resolved or str(target_resolved).startswith(
        str(base_resolved) + os.sep
    )


def safe_extract_zip(zip_path: str | Path, dest: str | Path) -> list[Path]:
    """把 ZIP 安全解压到 ``dest``，返回写出的文件路径列表。

    拒绝绝对路径与 ``..`` zip-slip；不创建符号链接。
    """
    zip_path = Path(zip_path)
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = info.filename
            if not name or info.is_dir() or name.endswith("/"):
                continue
            target = dest / name
            if not _is_within(dest, target):
                raise ValueError(f"ZIP 中存在越界路径，已拒绝解压：{name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, mode="r") as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out, length=1024 * 256)
            written.append(target)
    return written


def discover_subzips(outer_dir: str | Path) -> list[tuple[str, Path]]:
    """在已展开的批次目录中发现册级子 ZIP。

    返回 ``(册名, 子 ZIP 路径)``，按相对路径自然排序，重名茎加序号消歧。
    """
    outer_dir = Path(outer_dir)
    zips = [
        p
        for p in outer_dir.rglob("*")
        if p.is_file() and p.suffix.lower() == ".zip"
    ]
    zips.sort(key=lambda p: natural_key(p.relative_to(outer_dir).as_posix()))
    result: list[tuple[str, Path]] = []
    used_names: set[str] = set()
    for zpath in zips:
        volume_name = zpath.stem
        candidate = volume_name
        suffix = 2
        while candidate in used_names:
            candidate = f"{volume_name} ({suffix})"
            suffix += 1
        used_names.add(candidate)
        result.append((candidate, zpath))
    return result


def list_png_pages(volume_dir: str | Path) -> list[dict[str, str]]:
    """列出册目录内全部 PNG 扫描页，按页名自然排序。"""
    volume_dir = Path(volume_dir)
    pages = [
        p
        for p in volume_dir.rglob("*")
        if p.is_file() and p.suffix.lower() == ".png"
    ]
    pages.sort(key=lambda p: natural_key(p.relative_to(volume_dir).as_posix()))
    return [
        {"name": p.relative_to(volume_dir).as_posix(), "path": str(p)}
        for p in pages
    ]


def expand_volume_zip(subzip_path: str | Path, dest: str | Path) -> list[dict[str, str]]:
    """工位任务：解压一个册级子 ZIP 并列出其中的 PNG 页。"""
    safe_extract_zip(subzip_path, dest)
    return list_png_pages(dest)


# ---------------------------------------------------------------------------
# 缩图
# ---------------------------------------------------------------------------

THUMB_BOX = (224, 296)


def render_thumbnail(src_path: str | Path, thumb_path: str | Path,
                    box: tuple[int, int] = THUMB_BOX) -> str:
    """完整解码 PNG 并生成等比缩图（JPEG，白底）。

    解码失败（截断 / 伪装 / 不支持）时抛出异常，由任务层记录页名。
    """
    src_path = Path(src_path)
    thumb_path = Path(thumb_path)
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src_path) as im:
        # load() 会真正解码全部像素，截断/损坏在此暴露。
        im.load()
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            rgba = im.convert("RGBA")
            base = Image.new("RGB", rgba.size, "white")
            base.paste(rgba, mask=rgba.getchannel("A"))
        elif im.mode != "RGB":
            base = im.convert("RGB")
        else:
            base = im.copy()
        base.thumbnail(box, Image.Resampling.LANCZOS)
        base.save(thumb_path, format="JPEG", quality=88, optimize=True)
    return str(thumb_path)


# ---------------------------------------------------------------------------
# 样张排版几何（与绘制共用，便于测试按格子中心核对页序）
# ---------------------------------------------------------------------------

MARGIN_X = 48
COLS = 5
BOX_W = 232
BOX_H = 300
COL_GAP = 24
COL_PITCH = BOX_W + COL_GAP
CAPTION_H = 30
ROW_PITCH = BOX_H + CAPTION_H + 16
HEADER_H = 118
SEC_BAND_H = 42
SEC_HEAD_GAP = 14
SEC_GAP = 28
BOTTOM_PAD = 46
SHEET_WIDTH = MARGIN_X * 2 + COLS * BOX_W + (COLS - 1) * COL_GAP


def _caption_fit(draw: ImageDraw.ImageDraw, text: str, max_width: int,
                 sizes: tuple[int, ...] = (15, 14, 12)) -> tuple[ImageFont.ImageFont, str]:
    for size in sizes:
        font = load_font(size)
        if draw.textlength(text, font=font) <= max_width:
            return font, text
    font = load_font(sizes[-1])
    ellipsis = "…"
    while text and draw.textlength(text + ellipsis, font=font) > max_width:
        text = text[:-1]
    return font, text + ellipsis if text else ellipsis


def compute_layout(volumes: list[dict[str, Any]]) -> dict[str, Any]:
    """计算样张每个格子的位置。

    输入 ``volumes``: ``[{"name": 册名, "pages": [{"name": 页名, "thumb": 路径}]}]``。
    册与页都会按自然键排序（调用方也可预先排好）。
    """
    ordered_volumes = sorted(volumes, key=lambda v: natural_key(v["name"]))
    sections: list[dict[str, Any]] = []
    y = HEADER_H
    for volume in ordered_volumes:
        pages = sorted(volume["pages"], key=lambda p: natural_key(p["name"]))
        rows = max(1, math.ceil(len(pages) / COLS)) if pages else 0
        band_y = y
        grid_y = band_y + SEC_BAND_H + SEC_HEAD_GAP
        cells: list[dict[str, Any]] = []
        for index, page in enumerate(pages):
            row, col = divmod(index, COLS)
            x0 = MARGIN_X + col * COL_PITCH
            y0 = grid_y + row * ROW_PITCH
            box = (x0, y0, x0 + BOX_W, y0 + BOX_H)
            cells.append({
                "index": index,
                "volume": volume["name"],
                "page_name": page["name"],
                "thumb": page.get("thumb"),
                "box": box,
                "center": ((box[0] + box[2]) // 2, (box[1] + box[3]) // 2),
            })
        section_height = SEC_BAND_H + SEC_HEAD_GAP + rows * ROW_PITCH + SEC_GAP
        sections.append({
            "name": volume["name"],
            "page_count": len(pages),
            "band_y": band_y,
            "grid_y": grid_y,
            "cells": cells,
            "height": section_height,
        })
        y += section_height
    height = y + BOTTOM_PAD
    return {"width": SHEET_WIDTH, "height": height, "header_h": HEADER_H,
            "sections": sections}


def _draw_text_centered(draw: ImageDraw.ImageDraw, cx: float, cy: float,
                        text: str, font: ImageFont.ImageFont, fill: str) -> None:
    bbox = draw.textbbox((0, 0), text, font=font)
    w = bbox[2] - bbox[0]
    h = bbox[3] - bbox[1]
    draw.text((cx - w / 2 - bbox[0], cy - h / 2 - bbox[1]), text, font=font, fill=fill)


def compose_sheet(*, batch_name: str, volumes: list[dict[str, Any]],
                  out_path: str | Path, generated_at: datetime | None = None) -> Path:
    """把全部缩图按册名、页名排成一张 PNG 样张。"""
    layout = compute_layout(volumes)
    width, height = layout["width"], layout["height"]
    image = Image.new("RGB", (width, height), "#ffffff")
    draw = ImageDraw.Draw(image)

    f_title = load_font(30, bold=True)
    f_meta = load_font(16)
    f_sec = load_font(23, bold=True)
    f_count = load_font(16)
    f_footer = load_font(12)

    # ---- 顶部标题区 ----
    title = batch_name
    title_font = f_title
    while draw.textlength(title, font=title_font) > width - 2 * MARGIN_X and title_font.size > 18:
        title_font = load_font(title_font.size - 2, bold=True)
    draw.text((MARGIN_X, 30), title, font=title_font, fill="#1f2937")
    total_pages = sum(len(v["pages"]) for v in volumes)
    ts = (generated_at or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    meta = f"共 {len(volumes)} 册 · {total_pages} 页　|　按册名 / 页名自然排序　|　生成于 {ts}"
    draw.text((MARGIN_X, 76), meta, font=f_meta, fill="#6b7280")
    rule_y = HEADER_H - 14
    draw.line([(MARGIN_X, rule_y), (width - MARGIN_X, rule_y)], fill="#d1d5db", width=2)

    # ---- 各册分区 ----
    for section in layout["sections"]:
        band_y = section["band_y"]
        draw.rounded_rectangle(
            [MARGIN_X, band_y, width - MARGIN_X, band_y + SEC_BAND_H],
            radius=6, fill="#eef2f7",
        )
        sec_font = f_sec
        sec_name = section["name"]
        while draw.textlength(sec_name, font=sec_font) > width - 2 * MARGIN_X - 160 and sec_font.size > 15:
            sec_font = load_font(sec_font.size - 2, bold=True)
        bbox = draw.textbbox((0, 0), sec_name, font=sec_font)
        draw.text(
            (MARGIN_X + 16, band_y + (SEC_BAND_H - (bbox[3] - bbox[1])) / 2 - bbox[1]),
            sec_name, font=sec_font, fill="#111827",
        )
        count_text = f"{section['page_count']} 页"
        cbbox = draw.textbbox((0, 0), count_text, font=f_count)
        draw.text(
            (width - MARGIN_X - 16 - (cbbox[2] - cbbox[0]),
             band_y + (SEC_BAND_H - (cbbox[3] - cbbox[1])) / 2 - cbbox[1]),
            count_text, font=f_count, fill="#4b5563",
        )

        for cell in section["cells"]:
            x0, y0, x1, y1 = cell["box"]
            draw.rounded_rectangle([x0, y0, x1, y1], radius=4,
                                   fill="#fafafa", outline="#c9ced6", width=1)
            thumb_file = cell.get("thumb")
            if thumb_file and Path(thumb_file).is_file():
                with Image.open(thumb_file) as thumb:
                    thumb_rgb = thumb.convert("RGB")
                    tw, th = thumb_rgb.size
                    px = x0 + (BOX_W - tw) // 2
                    py = y0 + (BOX_H - th) // 2
                    image.paste(thumb_rgb, (px, py))
            caption_font, caption_text = _caption_fit(
                draw, cell["page_name"], BOX_W - 10)
            _draw_text_centered(
                draw, (x0 + x1) / 2, y1 + CAPTION_H / 2 + 2,
                caption_text, caption_font, "#1f2937",
            )

    # ---- 页脚 ----
    _draw_text_centered(
        draw, width / 2, height - BOTTOM_PAD / 2,
        "缩略图样张 · Flask + Pillow 自动排版 · 顺序以页名自然排序为准",
        f_footer, "#9ca3af",
    )

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    image.save(out_path, format="PNG", optimize=True)
    return out_path
