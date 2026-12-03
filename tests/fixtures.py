"""生成自测用的扫描页 PNG 与批次 ZIP（全部由 Pillow 现场绘制）。

目录约定与真实使用一致：
    <out>/batch_a.zip
        ├─ 第一册.zip
        │   ├─ page_1.png / page_2.png / page_10.png   （页名乱序写入）
        │   └─ ...
        └─ 第二册.zip ...
    <out>/batch_b.zip ...
    <out>/batch_bad.zip（其中一册含一个截断损坏的 broken.png）
    <out>/notazip.zip（伪装成 zip 的文本）

同时返回颜色清单，供测试按样张格子中心像素核对页序。
"""

from __future__ import annotations

import argparse
import json
import zipfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

FONT_CANDIDATES = [
    "/tmp/fonts/extracted/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]

# 每页一个高区分度主色（样张格子中心应采样到该色）
RED = (220, 38, 38)
BLUE = (37, 99, 235)
GREEN = (22, 163, 74)
AMBER = (217, 119, 6)
VIOLET = (124, 58, 237)
CYAN = (8, 145, 178)
PINK = (219, 39, 119)
LIME = (101, 163, 13)
GRAY = (90, 90, 100)


def _font(size: int = 40) -> ImageFont.ImageFont:
    for candidate in FONT_CANDIDATES:
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size)
            except OSError:
                continue
    return ImageFont.load_default()


def make_scan_png(path: Path, label: str, color: tuple[int, int, int],
                  size: tuple[int, int] = (720, 1000)) -> Path:
    """画一张带边框、色带和居中大色块的“扫描页”。"""
    w, h = size
    image = Image.new("RGB", size, (252, 252, 250))
    draw = ImageDraw.Draw(image)
    draw.rectangle([18, 18, w - 18, h - 18], outline=(60, 60, 60), width=5)
    draw.rectangle([40, 40, w - 40, 150], fill=color)
    draw.text((64, 72), label, fill="white", font=_font(42))
    # 居中大色块：缩图中心必然落在其中，便于像素级核对顺序
    draw.rectangle(
        [int(w * 0.18), int(h * 0.30), int(w * 0.82), int(h * 0.72)],
        fill=color,
    )
    for y in range(210, h - 130, 26):
        draw.line([(50, y), (w - 50, y)], fill=(236, 236, 236), width=2)
    draw.text((60, h - 92), "SCAN PAGE", fill=(120, 120, 120), font=_font(28))
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, format="PNG")
    return path


def _write_volume_subzip(volume_dir: Path, subzip_path: Path,
                         page_order: list[str]) -> None:
    """把册目录里的 PNG 按指定（乱序）顺序写入子 ZIP，弧名只用页文件名。"""
    with zipfile.ZipFile(subzip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in page_order:
            zf.write(volume_dir / name, arcname=name)


def _write_batch_zip(batch_path: Path, subzips: list[Path]) -> None:
    with zipfile.ZipFile(batch_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for subzip in subzips:
            zf.write(subzip, arcname=subzip.name)


def build_fixtures(out_dir: str | Path) -> dict[str, Any]:
    root = Path(out_dir)
    build = root / "_build"
    build.mkdir(parents=True, exist_ok=True)
    colors: dict[str, dict[str, list[int]]] = {}

    # ---- 批次 A：中文册名 + 数字页名自然排序考点（page_1 < page_2 < page_10）----
    batch_a = root / "batch_a.zip"
    a_spec = [
        ("第一册", [
            ("page_1.png", "第一册 page_1", RED),
            ("page_2.png", "第一册 page_2", BLUE),
            ("page_10.png", "第一册 page_10", GREEN),
        ]),
        ("第二册", [
            ("001.png", "第二册 001", AMBER),
            ("002.png", "第二册 002", VIOLET),
        ]),
    ]
    a_subzips: list[Path] = []
    for volume_name, pages in a_spec:
        volume_dir = build / "a" / volume_name
        colors[volume_name] = {}
        for fname, label, color in pages:
            make_scan_png(volume_dir / fname, label, color)
            colors[volume_name][fname] = list(color)
        # 故意逆序写入子 ZIP，证明排序来自页名而非 ZIP 顺序
        write_order = [fname for fname, _, _ in reversed(pages)]
        subzip = build / "a" / f"{volume_name}.zip"
        _write_volume_subzip(volume_dir, subzip, write_order)
        a_subzips.append(subzip)
    _write_batch_zip(batch_a, a_subzips)

    # ---- 批次 B：ASCII 册名，与 A 同时提交 ----
    batch_b = root / "batch_b.zip"
    b_spec = [
        ("vol-alpha", [
            ("a1.png", "vol-alpha a1", CYAN),
            ("a2.png", "vol-alpha a2", PINK),
        ]),
        ("vol-beta", [
            ("b1.png", "vol-beta b1", LIME),
        ]),
    ]
    b_subzips: list[Path] = []
    for volume_name, pages in b_spec:
        volume_dir = build / "b" / volume_name
        colors[volume_name] = {}
        for fname, label, color in pages:
            make_scan_png(volume_dir / fname, label, color)
            colors[volume_name][fname] = list(color)
        subzip = build / "b" / f"{volume_name}.zip"
        _write_volume_subzip(volume_dir, subzip, [f for f, _, _ in pages])
        b_subzips.append(subzip)
    _write_batch_zip(batch_b, b_subzips)

    # ---- 坏批次：一册正常，另一册含截断 PNG ----
    batch_bad = root / "batch_bad.zip"
    bad_subzips: list[Path] = []
    good_vol = build / "bad" / "好册"
    make_scan_png(good_vol / "ok1.png", "好册 ok1", RED)
    make_scan_png(good_vol / "ok2.png", "好册 ok2", BLUE)
    colors["好册"] = {"ok1.png": list(RED), "ok2.png": list(BLUE)}
    good_sub = build / "bad" / "好册.zip"
    _write_volume_subzip(good_vol, good_sub, ["ok1.png", "ok2.png"])
    bad_subzips.append(good_sub)

    broken_vol = build / "bad" / "坏册"
    make_scan_png(broken_vol / "good.png", "坏册 good", GREEN)
    colors["坏册"] = {"good.png": list(GREEN), "broken.png": list(GRAY)}
    # 取一张真实 PNG 的前 1200 字节，制造“可打开但解码截断”的坏页
    valid = make_scan_png(broken_vol / "_tmp_valid.png", "tmp", GRAY)
    raw = valid.read_bytes()
    (broken_vol / "broken.png").write_bytes(raw[:1200])
    valid.unlink()
    broken_sub = build / "bad" / "坏册.zip"
    _write_volume_subzip(broken_vol, broken_sub, ["good.png", "broken.png"])
    bad_subzips.append(broken_sub)
    _write_batch_zip(batch_bad, bad_subzips)

    # ---- 伪装 ZIP ----
    notazip = root / "notazip.zip"
    notazip.write_text("this is not a zip archive\n", encoding="utf-8")

    # ---- 双坏页批次：两册各含一个截断 PNG，用于补传并行/交错测试 ----
    batch_bad2 = root / "batch_bad2.zip"
    bad2_subzips: list[Path] = []
    for vol_name, good_name, bad_name, good_color in (
        ("坏册甲", "ok_a.png", "broken_a.png", RED),
        ("坏册乙", "ok_b.png", "broken_b.png", BLUE),
    ):
        vol_dir = build / "bad2" / vol_name
        make_scan_png(vol_dir / good_name, f"{vol_name} {good_name}", good_color)
        tmp = make_scan_png(vol_dir / "_tmp.png", "tmp", GRAY)
        (vol_dir / bad_name).write_bytes(tmp.read_bytes()[:1200])
        tmp.unlink()
        colors.setdefault(vol_name, {})[good_name] = list(good_color)
        sub = build / "bad2" / f"{vol_name}.zip"
        _write_volume_subzip(vol_dir, sub, [good_name, bad_name])
        bad2_subzips.append(sub)
    _write_batch_zip(batch_bad2, bad2_subzips)

    manifest = {
        "batch_a": str(batch_a),
        "batch_b": str(batch_b),
        "batch_bad": str(batch_bad),
        "batch_bad2": str(batch_bad2),
        "notazip": str(notazip),
        "colors": colors,
    }
    (root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="生成自测用批次 ZIP 夹具")
    parser.add_argument("out_dir", help="夹具输出目录（建议新空目录）")
    args = parser.parse_args()
    manifest = build_fixtures(args.out_dir)
    print(json.dumps({k: v for k, v in manifest.items() if k != "colors"},
                     ensure_ascii=False, indent=2))
    print("颜色清单:", Path(args.out_dir) / "manifest.json")


if __name__ == "__main__":
    main()
