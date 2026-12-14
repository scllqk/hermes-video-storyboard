#!/usr/bin/python3
"""screen_ocr.py - OCR captured screen frames into text lines.

Screen content is mostly text, so a storyboard sheet alone loses the
information.  This reuses dsh-video-storyboard's OCR bridge (same engine,
same version handling) to read every sampled frame and emit JSON:

    {"engine": "rapidocr", "frames": [{"file": "f_0001.jpg", "text": "...",
                                      "lines": [{"y": 12.0, "text": "...", "conf": 0.97}]}]}

`--regions` adds a second, sharper pass: a JSON map of
`{frame_file: [x0, y0, x1, y1]}` (normalised 0-1) tells us where the screen
changed, so that area is cropped at native resolution (and upscaled when it
is small) instead of being shrunk with the whole frame.  Lines from the zoom
pass replace the coarse ones inside the box, which is what fixes OCR
mistakes on small text (`tine.sleep` -> `time.sleep`).

Must run under the system python (/usr/bin/python3) with a clean environment
(no PYTHONPATH / VIRTUAL_ENV) - the Hermes venv ships an incompatible PIL.
"""

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

BRIDGE_DIR = os.path.join(
    os.environ.get("VIDEO_STORYBOARD_DIR", "<dsh-video-storyboard>"), "src"
)
sys.path.insert(0, BRIDGE_DIR)


def _rows_of(bridge, ocr, engine_name, path, min_conf):
    """OCR 一张图，返回 [(x, y, text, conf)]（图片自身坐标，左上角为 y）。"""
    out = []
    for box, txt, conf in bridge._rows(bridge._run(ocr, engine_name, str(path))):
        if not txt or conf < min_conf:
            continue
        xs = [pt[0] for pt in box] if box else [0.0]
        ys = [pt[1] for pt in box] if box else [0.0]
        out.append((sum(xs) / len(xs), min(ys), str(txt), round(float(conf), 3)))
    return out


def _in_box(x, y, rect, margin=4.0):
    x0, y0, x1, y1 = rect
    return (x0 - margin) <= x <= (x1 + margin) and (y0 - margin) <= y <= (y1 + margin)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True, help="帧目录")
    ap.add_argument("--out", required=True, help="输出 JSON")
    ap.add_argument("--max", type=int, default=8, help="最多 OCR 几张")
    ap.add_argument("--min-conf", type=float, default=0.5)
    ap.add_argument("--max-chars", type=int, default=4000)
    ap.add_argument("--max-width", type=int, default=1280,
                    help="超过这个宽度先缩小再 OCR（识别模型在 1280 附近最稳也最快）")
    ap.add_argument("--regions", default="",
                    help="JSON: {帧文件名: [x0,y0,x1,y1]}（归一化），这些区域按原生分辨率再 OCR 一遍")
    ap.add_argument("--zoom-width", type=int, default=1000,
                    help="裁剪区域窄于这个宽度时放大到差不多这么宽再识别")
    args = ap.parse_args()

    import ocr_bridge  # noqa: E402  (需要上面的 sys.path)
    from PIL import Image

    regions = {}
    if args.regions:
        try:
            regions = json.loads(Path(args.regions).read_text(encoding="utf-8")) or {}
        except (OSError, ValueError):
            regions = {}

    paths = sorted(
        [p for p in Path(args.input).iterdir()
         if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg")],
        key=lambda p: p.name,
    )[: max(0, args.max)]
    if not paths:
        print(json.dumps({"ok": False, "error": f"{args.input} 里没有图片"}, ensure_ascii=False))
        return 0

    RapidOCR, engine_name = ocr_bridge._load()
    ocr = ocr_bridge._make(RapidOCR, engine_name)

    tmpdir = tempfile.mkdtemp(prefix="screen-ocr-")
    frames = []
    zoomed = 0
    try:
        for p in paths:
            im = Image.open(p).convert("RGB")
            ow, oh = im.size

            # ① 整帧（缩到 max_width）
            full = im
            if args.max_width > 0 and ow > args.max_width:
                full = im.resize((args.max_width, round(oh * args.max_width / ow)))
            fpath = Path(tmpdir) / (p.stem + "_full.png")
            full.save(fpath)
            scale = full.width / ow
            lines = [{"x": round(x / scale, 1), "y": round(y / scale, 1), "text": t,
                      "conf": c, "src": "full"}
                     for x, y, t, c in _rows_of(ocr_bridge, ocr, engine_name, fpath, args.min_conf)]

            # ② 变化区域（原生分辨率，必要时放大）
            rect = regions.get(p.name)
            if rect:
                x0, y0, x1, y1 = (max(0.0, min(1.0, float(v))) for v in rect)
                box = (round(x0 * ow), round(y0 * oh), round(x1 * ow), round(y1 * oh))
                if box[2] - box[0] >= 8 and box[3] - box[1] >= 8:
                    crop = im.crop(box)
                    factor = 1.0
                    if crop.width < args.zoom_width:
                        factor = min(4.0, args.zoom_width / max(1, crop.width))
                        crop = crop.resize((round(crop.width * factor), round(crop.height * factor)))
                    zpath = Path(tmpdir) / (p.stem + "_zoom.png")
                    crop.save(zpath)
                    zlines = [{"x": round(box[0] + x / factor, 1), "y": round(box[1] + y / factor, 1),
                               "text": t, "conf": c, "src": "zoom"}
                              for x, y, t, c in _rows_of(ocr_bridge, ocr, engine_name, zpath, args.min_conf)]
                    if zlines:
                        zoomed += 1
                        lines = [ln for ln in lines if not _in_box(ln["x"], ln["y"], box)] + zlines

            lines.sort(key=lambda ln: (ln["y"], ln["x"]))
            text = "\n".join(ln["text"] for ln in lines)[: args.max_chars]
            frames.append({"file": p.name, "text": text, "lines": lines})
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    payload = {"ok": True, "engine": engine_name, "frames": frames, "zoomed": zoomed,
               "chars": sum(len(f["text"]) for f in frames)}
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"ok": True, "engine": engine_name, "frames": len(frames), "zoomed": zoomed,
                      "chars": payload["chars"], "out": args.out}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
