"""video-storyboard tools for Hermes.

Wraps the standalone ``dsh-video-storyboard`` CLI (Node, zero runtime deps) so
Hermes can turn a video - or a directory of frames - into packed storyboard
sheets plus a citable timestamp manifest.

The CLI lives outside this plugin (default ``<dsh-video-storyboard>``,
override with ``VIDEO_STORYBOARD_DIR``).  Nothing here re-implements the
algorithms: cut detection, tiering, DP packing and sheet rendering all stay in
the CLI's own code.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from tools.registry import tool_result

TOOLSET = "vision"

_HOME = Path.home()
_HERE = Path(__file__).resolve().parent
_CLI_DIR = Path(
    os.environ.get("VIDEO_STORYBOARD_DIR", str(_HOME / "saos-3624" / "dsh-video-storyboard"))
).expanduser()
_SCRATCH = _HOME / ".hermes" / "cache" / "scratch" / "video-storyboard"
# portal_grab.py needs python3-gi, which the Hermes venv doesn't ship.
_SYSTEM_PY = os.environ.get("VIDEO_STORYBOARD_PY", "/usr/bin/python3")

# 采集层按平台分派：Linux 走 GNOME/Portal，macOS 走 screencapture，Windows 走 PowerShell+.NET。
IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

_PLATFORM = "windows" if IS_WIN else ("macos" if IS_MAC else ("linux" if IS_LINUX else sys.platform))

_STRATEGIES = ("auto", "compact", "standard", "native", "skim", "full", "brief")
_DETAILS = ("low", "med", "high")


def _node() -> str:
    node = shutil.which("node")
    if not node:
        raise RuntimeError("找不到 node（需要 Node 18+ 才能跑 storyboard CLI）")
    return node


def _cli() -> Path:
    cli = _CLI_DIR / "bin" / "storyboard.mjs"
    if not cli.exists():
        raise RuntimeError(
            f"找不到 storyboard CLI：{cli}（设置 VIDEO_STORYBOARD_DIR 指向仓库根目录）"
        )
    return cli


_ENV_STRIP = ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME", "CONDA_PREFIX")


def _clean_env() -> dict:
    """去掉会把 Hermes venv 的包（尤其坏掉的 PIL）灌给系统 python 的环境变量。

    OCR 桥用的是 /usr/bin/python3 + rapidocr；继承 Hermes 的 PYTHONPATH 时
    `import rapidocr_onnxruntime` 会撞上 venv 里不兼容的 PIL（_imaging 缺失）。
    """
    env = dict(os.environ)
    for key in _ENV_STRIP:
        env.pop(key, None)
    return env


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout, cwd=str(_CLI_DIR),
        env=_clean_env(),
    )


def _frames_to_video(frames_dir: Path, fps: float, out: Path) -> Path:
    """Synthesize a video from an image sequence so any frame source can be used."""
    exts = {".jpg": "*.jpg", ".jpeg": "*.jpeg", ".png": "*.png", ".webp": "*.webp"}
    pattern = None
    for ext, glob in exts.items():
        if any(p.suffix.lower() == ext for p in frames_dir.iterdir() if p.is_file()):
            pattern = glob
            break
    if not pattern:
        raise RuntimeError(f"{frames_dir} 里没有 jpg/png/webp 图片")
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-framerate", str(fps),
        "-pattern_type", "glob", "-i", str(frames_dir / pattern),
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18",
        str(out),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg 合成帧序列失败：{(r.stderr or '').strip()[-400:]}")
    return out


def _storyboard(args: dict) -> dict:
    raw = str(args.get("input") or "").strip()
    if not raw:
        return {"success": False, "error": "input 不能为空（视频路径 / URL / 帧目录）"}

    is_url = raw.startswith(("http://", "https://"))
    src = Path(raw).expanduser() if not is_url else None
    if src is not None and not src.exists():
        return {"success": False, "error": f"输入不存在：{src}"}

    stamp = time.strftime("%Y%m%d-%H%M%S")
    work = Path(args.get("out_dir") or (_SCRATCH / f"{stamp}_{os.getpid()}")).expanduser()
    work.mkdir(parents=True, exist_ok=True)

    if src is not None and src.is_dir():
        src = _frames_to_video(src, float(args.get("fps") or 1), work / "frames.mp4")

    out_png = work / "sheet.png"
    manifest = work / "manifest.json"

    cmd = [_node(), str(_cli()), str(src), "--out", str(out_png), "--manifest", str(manifest)]
    if args.get("frames"):
        cmd += ["--frames", str(int(args["frames"]))]
    if args.get("max_sheets"):
        cmd += ["--max-sheets", str(int(args["max_sheets"]))]
    strategy = args.get("strategy")
    if strategy:
        if strategy not in _STRATEGIES:
            return {"success": False, "error": f"strategy 必须是 {', '.join(_STRATEGIES)}"}
        cmd += ["--strategy", strategy]
    for key, flag in (("from_s", "--from"), ("to_s", "--to"), ("segment", "--segment"),
                      ("budget", "--budget")):
        if args.get(key) not in (None, "", 0):
            cmd += [flag, str(args[key])]
    if args.get("transcript") == "off":
        cmd += ["--transcript", "off"]
    if args.get("transcript_file"):
        cmd += ["--transcript-file", str(Path(args["transcript_file"]).expanduser())]
    detail = args.get("detail")
    if detail:
        if detail not in _DETAILS:
            return {"success": False, "error": f"detail 必须是 {', '.join(_DETAILS)}"}
        cmd += ["--detail", detail]
    if args.get("pick"):
        cmd += ["--pick", str(args["pick"])]
    if args.get("text_only"):
        cmd += ["--text"]
    # 原工具契约（tool-spec.js）里有、插件重做时漏掉的参数，全部透传：
    # threshold/scan-gap/integral 是切分旋钮，tier-map 是档位映射，burn 是格号烧录，
    # dry-run 只算账不出图，cell-range 只出指定格，quality/scan-height 管下载清晰度，
    # cookies/allow-anonymous 管登录墙，ocr/hotwords 管转写质量，source-hash 是缓存键。
    if args.get("threshold") not in (None, ""):
        cmd += ["--threshold", str(args["threshold"])]
    if args.get("scan_gap") not in (None, ""):
        cmd += ["--scan-gap", str(args["scan_gap"])]
    if args.get("integral") is not None:
        cmd += ["--integral", "on" if args["integral"] else "off"]
    if args.get("integral_seconds") not in (None, "", 0):
        cmd += ["--integral-seconds", str(args["integral_seconds"])]
    if args.get("tier_map"):
        cmd += ["--tier-map", args["tier_map"] if isinstance(args["tier_map"], str)
                else json.dumps(args["tier_map"])]
    if args.get("burn"):
        cmd += ["--burn", str(args["burn"])]
    if args.get("dry_run"):
        cmd += ["--dry-run"]
    if args.get("cell_range"):
        cr = args["cell_range"]
        cmd += ["--cell-range", cr if isinstance(cr, str)
                else "-".join(str(x) for x in cr[:2])]
    if args.get("quality"):
        cmd += ["--quality", str(args["quality"])]
    if args.get("scan_height") not in (None, "", 0):
        cmd += ["--scan-height", str(args["scan_height"])]
    if args.get("zoom_height") not in (None, "", 0):
        cmd += ["--zoom-height", str(args["zoom_height"])]
    if args.get("cookies"):
        cmd += ["--cookies", str(Path(args["cookies"]).expanduser())]
    if args.get("allow_anonymous"):
        cmd += ["--allow-anonymous"]
    if args.get("ocr") is not None:
        cmd += ["--ocr", "on" if args["ocr"] else "off"]
    if args.get("hotwords"):
        cmd += ["--hotwords", str(args["hotwords"])]
    if args.get("source_hash"):
        cmd += ["--source-hash"]
    # --batch N：整片按 N 秒步长分段逐个出图（窗口边界吸附切点，除非 no_snap），
    # 产出是 sheet-w01.png… + sheet-timeline.md，没有 manifest —— 返回值在下面单独收。
    if args.get("batch") not in (None, "", 0):
        cmd += ["--batch", str(args["batch"])]
        if args.get("no_snap"):
            cmd += ["--no-snap"]

    timeout = int(args.get("timeout") or 900)
    t0 = time.time()
    r = _run(cmd, timeout)
    elapsed = round(time.time() - t0, 1)

    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip()[-800:]
        return {"success": False, "error": f"storyboard CLI 退出码 {r.returncode}", "detail": tail,
                "elapsed_s": elapsed}

    if args.get("batch") not in (None, "", 0):
        # batch 模式没有 manifest：收 sheet-w*.png + 时间线表（CLI 汇总打在 stdout 尾部）
        batch_sheets = sorted(work.glob(f"{out_png.stem}-w*.png"))
        timeline = work / f"{out_png.stem}-timeline.md"
        if not batch_sheets:
            return {"success": False, "error": "batch 跑完但没找到分段图",
                    "stdout": (r.stdout or "").strip()[-1200:], "elapsed_s": elapsed}
        return {"success": True, "elapsed_s": elapsed, "mode": "batch",
                "sheets": [str(p) for p in batch_sheets],
                "timeline": str(timeline) if timeline.exists() else None,
                "stdout_tail": (r.stdout or "").strip()[-2000:]}

    if not manifest.exists():
        if out_png.exists():
            return {"success": True, "elapsed_s": elapsed, "sheets": [str(out_png)],
                    "stdout": (r.stdout or "").strip()[-1200:]}
        return {"success": False, "error": "CLI 没有产出 manifest 或图片",
                "stdout": (r.stdout or "").strip()[-1200:]}

    data = json.loads(manifest.read_text(encoding="utf-8"))
    entries = data.get("sheets") or []
    sheets = []
    for entry in entries:
        n = entry.get("sheet")
        # 单张时 CLI 就用给定的文件名；多张时才是 name-1.png, name-2.png…
        candidates = [out_png.with_name(f"{out_png.stem}-{n}{out_png.suffix}")]
        if len(entries) == 1:
            candidates.insert(0, out_png)
        path = next((p for p in candidates if p.exists()), None)
        cells = entry.get("cells") or []
        sheets.append({
            "sheet": n,
            "path": str(path) if path else None,
            "size": [entry.get("width"), entry.get("height")],
            "cells": len(cells),
            "from_s": min((c.get("t_start", 0) for c in cells), default=0),
            "to_s": max((c.get("t_end", 0) for c in cells), default=0),
        })

    plan = data.get("plan") or {}
    summary = data.get("summary") or {}
    transcript = data.get("transcript") or {}
    return {
        "success": True,
        "elapsed_s": elapsed,
        "manifest": str(manifest),
        "window": data.get("window"),
        "threshold": data.get("threshold"),
        "scan": {
            "frames": summary.get("frames"),
            "max_score": summary.get("max"),
            "p99": summary.get("p99"),
        },
        "plan": {k: plan.get(k) for k in ("cells", "sheets", "frames", "produced", "strategy", "strategyNote")},
        "transcript": {k: transcript.get(k) for k in ("source", "model", "segments", "chars")},
        "sheets": sheets,
        "hint": "用 vision_analyze 逐张读 sheets[].path；需要定位时读 manifest 里对应 cell 的 t_start/t_end。",
    }


async def video_storyboard(args, **kwargs):
    try:
        return tool_result(_storyboard(dict(args or {})))
    except subprocess.TimeoutExpired:
        return tool_result({"success": False, "error": "storyboard 超时（调大 timeout 或缩短 --to）"})
    except Exception as exc:  # noqa: BLE001 - surfaced to the model
        return tool_result({"success": False, "error": str(exc)})


# ---------- 原项目其余 7 个工具（bridge.mjs → CLI 核心库） ----------
#
# 插件重做时只接了 video_storyboard，其余原工具全丢了：这里经 bridge.mjs
# 直接调 CLI 的 src/storyboard/* 核心（与原 DSH 工具同一份实现），
# 宿主附件那步换成落盘返回路径。参数名与原契约（tool-spec.js）一致，蛇形入参在
# 调用处转驼峰。

def _bridge(cmd: str, args: dict, timeout: int = 600) -> dict:
    bridge = _HERE / "bridge.mjs"
    if not bridge.exists():
        raise RuntimeError(f"找不到 bridge.mjs：{bridge}")
    env = _clean_env()
    env["VIDEO_STORYBOARD_CLI_ROOT"] = str(_CLI_DIR)
    r = subprocess.run(
        [_node(), str(bridge)], input=json.dumps({"cmd": cmd, "args": args}),
        capture_output=True, text=True, timeout=timeout, cwd=str(_CLI_DIR), env=env,
    )
    marker = "@@RESULT@@"
    lines = [ln for ln in (r.stdout or "").splitlines() if ln.startswith(marker)]
    if not lines:
        tail = (r.stderr or r.stdout or "").strip()[-800:]
        return {"success": False, "error": f"bridge[{cmd}] 无结果（退出码 {r.returncode}）", "detail": tail}
    data = json.loads(lines[-1][len(marker):])
    if not data.get("success"):
        data.setdefault("detail", (r.stderr or "").strip()[-800:])
    return data


_SNAKE_TO_CAMEL = {
    "allow_anonymous": "allowAnonymous", "transcript_file": "transcriptFile",
    "cell_id": "cellId", "scan_gap": "scanGap", "integral_seconds": "integralSeconds",
    "max_frames": "maxFrames", "tier_map": "tierMap", "max_sheets": "maxSheets",
    "cut_floor": "cutFloor", "top_short": "topShort", "min_chars": "minChars",
    "max_long": "maxLong", "filter_ads": "filterAds", "all_parts": "allParts",
    "max_gap_sec": "maxGapSec", "max_strips": "maxStrips", "step_sec": "stepSec",
    "zoom_height": "zoomHeight", "scan_height": "scanHeight", "source_hash": "sourceHash",
    "out_dir": "outDir",
}


def _bridge_tool(cmd: str, args: dict, timeout: int = 600) -> dict:
    """统一包装：展开 input 的 ~、蛇形参数转驼峰，并给图片类结果补下一步提示。"""
    args = dict(args or {})
    for snake, camel in _SNAKE_TO_CAMEL.items():
        if snake in args:
            args.setdefault(camel, args.pop(snake))
    args.pop("timeout", None)
    if args.get("input"):
        args["input"] = str(Path(args["input"]).expanduser()) \
            if not str(args["input"]).startswith(("http://", "https://")) else str(args["input"])
    if args.get("cookies"):
        args["cookies"] = str(Path(args["cookies"]).expanduser())
    if args.get("transcriptFile"):
        args["transcriptFile"] = str(Path(args["transcriptFile"]).expanduser())
    out = _bridge(cmd, args, timeout)
    if out.get("success") and out.get("images"):
        out["hint"] = "用 vision_analyze 读 images[] 里的图片路径。"
    return out


async def video_probe(args, **kwargs):
    try:
        return tool_result(_bridge_tool("probe", args))
    except subprocess.TimeoutExpired:
        return tool_result({"success": False, "error": "probe 超时"})
    except Exception as exc:  # noqa: BLE001
        return tool_result({"success": False, "error": str(exc)})


async def video_help(args, **kwargs):
    try:
        return tool_result(_bridge_tool("help", args))
    except Exception as exc:  # noqa: BLE001
        return tool_result({"success": False, "error": str(exc)})


async def video_locate(args, **kwargs):
    try:
        timeout = int((args or {}).get("timeout") or 900)
        return tool_result(_bridge_tool("locate", args, timeout))
    except subprocess.TimeoutExpired:
        return tool_result({"success": False, "error": "locate 超时（首次要补跑转写，调大 timeout）"})
    except Exception as exc:  # noqa: BLE001
        return tool_result({"success": False, "error": str(exc)})


async def video_danmaku(args, **kwargs):
    try:
        return tool_result(_bridge_tool("danmaku", args))
    except subprocess.TimeoutExpired:
        return tool_result({"success": False, "error": "danmaku 超时"})
    except Exception as exc:  # noqa: BLE001
        return tool_result({"success": False, "error": str(exc)})


def _work_dir(args: dict, prefix: str) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    work = Path(args.get("out_dir") or (_SCRATCH / f"{stamp}_{os.getpid()}_{prefix}")).expanduser()
    work.mkdir(parents=True, exist_ok=True)
    return work


async def video_zoom(args, **kwargs):
    try:
        args = dict(args or {})
        args["outDir"] = str(_work_dir(args, "zoom"))
        timeout = int(args.pop("timeout", 0) or 600)
        return tool_result(_bridge_tool("zoom", args, timeout))
    except subprocess.TimeoutExpired:
        return tool_result({"success": False, "error": "zoom 超时（链接模式要重下高清流，调大 timeout）"})
    except Exception as exc:  # noqa: BLE001
        return tool_result({"success": False, "error": str(exc)})


async def video_index(args, **kwargs):
    try:
        args = dict(args or {})
        args["outDir"] = str(_work_dir(args, "index"))
        timeout = int(args.pop("timeout", 0) or 300)
        return tool_result(_bridge_tool("index", args, timeout))
    except subprocess.TimeoutExpired:
        return tool_result({"success": False, "error": "index 超时"})
    except Exception as exc:  # noqa: BLE001
        return tool_result({"success": False, "error": str(exc)})


async def video_subtitles(args, **kwargs):
    try:
        args = dict(args or {})
        args["outDir"] = str(_work_dir(args, "subs"))
        timeout = int(args.pop("timeout", 0) or 600)
        return tool_result(_bridge_tool("subtitles", args, timeout))
    except subprocess.TimeoutExpired:
        return tool_result({"success": False, "error": "subtitles 超时（链接模式需先取流）"})
    except Exception as exc:  # noqa: BLE001
        return tool_result({"success": False, "error": str(exc)})


def _powershell() -> str:
    """Windows PowerShell 5.1 优先，只有 pwsh（PowerShell 7）时也能用。"""
    return shutil.which("powershell") or shutil.which("pwsh") or "powershell"


def _win_capture_ps(path: Path, index: int, window: bool) -> str:
    """Windows 抓屏脚本：.NET CopyFromScreen，不需要任何第三方工具。"""
    win = ""
    if window:
        win = r"""
Add-Type @'
using System;
using System.Runtime.InteropServices;
public class Win32 {
  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);
}
'@
$h = [Win32]::GetForegroundWindow(); $r = New-Object Win32+RECT
[Win32]::GetWindowRect($h, [ref]$r) | Out-Null
$s = New-Object Drawing.Rectangle $r.Left, $r.Top, ($r.Right - $r.Left), ($r.Bottom - $r.Top)
"""
    rect = ("$s = [System.Windows.Forms.Screen]::AllScreens[%d].Bounds" % index if index >= 0
            else "$s = [System.Windows.Forms.SystemInformation]::VirtualScreen")
    target = str(path).replace("'", "''")
    return f"""Add-Type -AssemblyName System.Windows.Forms,System.Drawing
Add-Type @'
using System;
using System.Runtime.InteropServices;
public class Dpi {{ [DllImport("user32.dll")] public static extern bool SetProcessDPIAware(); }}
'@
[Dpi]::SetProcessDPIAware() | Out-Null
{win}{'' if window else rect}
$bmp = New-Object Drawing.Bitmap $s.Width, $s.Height
$g = [Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($s.X, $s.Y, 0, 0, $bmp.Size)
$bmp.Save('{target}', [Drawing.Imaging.ImageFormat]::Png)
$g.Dispose(); $bmp.Dispose()
"""


def _capture_shot(path: Path, monitor: int | None = None, window: bool = False) -> dict | None:
    """抓一帧到 path。

    Linux 用 gnome-screenshot（整屏，显示器靠事后裁剪）；macOS 用 screencapture
    （-D 直接抓某块屏，-w 交互选窗口）；Windows 用 PowerShell + .NET CopyFromScreen。
    返回 None 表示本平台没有可用的抓屏方式，返回 {"error": ...} 表示抓取失败。
    """
    if IS_MAC:
        cmd = [shutil.which("screencapture") or "/usr/sbin/screencapture", "-x", "-t", "png"]
        if monitor is not None and not window:
            cmd += ["-D", str(int(monitor) + 1)]
        if window:
            cmd += ["-o", "-w"]          # 交互：点一下要抓的窗口
        cmd.append(str(path))
    elif IS_WIN:
        idx = int(monitor) if monitor is not None else -1
        cmd = [_powershell(), "-NoProfile", "-NonInteractive", "-Command",
               _win_capture_ps(path, idx, window)]
    else:
        shot = shutil.which("gnome-screenshot")
        if not shot:
            return None
        cmd = [shot] + (["-w"] if window else []) + ["-f", str(path)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"error": f"抓屏失败：{exc}"}
    if r.returncode != 0 or not path.exists():
        detail = (r.stderr or r.stdout or "").strip()[-300:]
        return {"error": f"抓屏失败（exit {r.returncode}）{('：' + detail) if detail else ''}"}
    return {}


def _grab_shots(frames: Path, seconds: float, fps: float, region, window: bool = False,
                monitor: int | None = None) -> dict | None:
    """连续抓帧（低帧率、窗口或指定显示器时走这条路）。不可用时返回 None。"""
    n = max(1, int(round(seconds * fps)))
    interval = 1.0 / fps
    t_first = None
    for i in range(n):
        t0 = time.time()
        path = frames / f"f_{i + 1:04d}.png"
        res = _capture_shot(path, monitor=monitor, window=window)
        if res is None:
            return None
        if res.get("error"):
            return res
        if region:
            x, y, w, h = region
            if i == 0:
                # 越界裁剪不会报错，只会补白/黑：先量一下真实屏幕再裁
                size = _img_size(path)
                if size and (x < 0 or y < 0 or x + w > size[0] or y + h > size[1]):
                    return {"error": f"裁剪区域 {x},{y},{w}x{h} 超出屏幕 {size[0]}x{size[1]}"
                                     "（多屏缩放不一致时显示器矩形是推算值；可改用 region 手工指定）"}
            if not _img_crop(path, x, y, w, h):
                return {"error": "裁剪失败（需要 Pillow 或 ImageMagick）"}
        if t_first is None:
            t_first = time.time() - t0
        time.sleep(max(0.0, interval - (time.time() - t0)))
    return {"source": _PLATFORM, "frames": n, "shot_cost_s": round(t_first or 0, 2)}


def _text_digest(frames: list[dict], cap: int = 40) -> list[dict]:
    """把逐帧 OCR 文字压成「变化清单」：每帧相对上一帧新增/消失的行。

    眼睛要的是「变了什么」，不是每帧把整屏重读一遍。
    """
    out, prev = [], set()
    for f in frames:
        lines = [ln.strip() for ln in (f.get("text") or "").split("\n") if ln.strip()]
        cur = set(lines)
        out.append({
            "file": f.get("file"),
            "new": [ln for ln in lines if ln not in prev][:cap],
            "gone": sorted(prev - cur)[:cap],
        })
        prev = cur
    return out


def _pil():
    """Pillow：Hermes 运行环境自带，跨平台且比外部命令快；没有就退回 ImageMagick。"""
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001 - 可选依赖
        return None
    return Image


def _imagemagick() -> str | None:
    """convert/magick 可执行文件。Windows 自带的 convert.exe 是文件系统工具，绝不能用。"""
    if IS_WIN:
        return shutil.which("magick")
    return shutil.which("magick") or shutil.which("convert")


def _img_gray(path: Path, w: int, h: int) -> bytes | None:
    """缩到 w×h 的 8 位灰度原始像素（指纹/差分都用它）。"""
    Image = _pil()
    if Image is not None:
        try:
            with Image.open(path) as im:
                return im.convert("L").resize((w, h), Image.LANCZOS).tobytes()
        except Exception:  # noqa: BLE001 - 坏帧按失败处理
            pass
    exe = _imagemagick()
    if not exe:
        return None
    r = subprocess.run([exe, str(path), "-resize", f"{w}x{h}!", "-colorspace", "Gray",
                        "-depth", "8", "pgm:-"], capture_output=True, timeout=30)
    if r.returncode != 0 or len(r.stdout) < w * h:
        return None
    return r.stdout[-w * h:]


def _img_size(path: Path) -> tuple[int, int] | None:
    Image = _pil()
    if Image is not None:
        try:
            with Image.open(path) as im:
                return im.size
        except Exception:  # noqa: BLE001
            pass
    exe = _imagemagick()
    if not exe:
        return None
    cmd = [exe, "identify"] if exe.endswith("magick") else [shutil.which("identify") or "identify"]
    r = subprocess.run(cmd + ["-format", "%w %h", str(path)], capture_output=True, text=True, timeout=30)
    try:
        w, h = (int(v) for v in r.stdout.split())
    except ValueError:
        return None
    return w, h


def _img_crop(path: Path, x: int, y: int, w: int, h: int) -> bool:
    """原地裁剪。先读进内存再写回，Windows 上也不会撞文件锁。"""
    Image = _pil()
    if Image is not None:
        try:
            im = Image.open(path)
            im.load()
            im.crop((x, y, x + w, y + h)).save(path)
            im.close()
            return True
        except Exception:  # noqa: BLE001
            pass
    exe = _imagemagick()
    if not exe:
        return False
    r = subprocess.run([exe, str(path), "-crop", f"{w}x{h}+{x}+{y}", "+repage", str(path)],
                       capture_output=True, timeout=60)
    return r.returncode == 0


def _fingerprint(path: Path) -> bytes | None:
    """16×9 灰度指纹（144 字节），跟原项目 scan.js 的口径一致。"""
    return _img_gray(path, 16, 9)


def _mean_diff(a: bytes, b: bytes) -> float:
    return sum(abs(x - y) for x, y in zip(a, b)) / max(1, min(len(a), len(b)))


def _small_gray(path: Path, w: int = 640, h: int = 360) -> bytes | None:
    return _img_gray(path, w, h)


def _diff_stats(a: bytes, b: bytes, w: int = 640, tol: int = 12) -> tuple[float, list[int] | None]:
    """逐像素比较：返回 (变化占比, 变化区域包围盒[x0,y0,x1,y1]（640×360 坐标）)。"""
    n = 0
    x0 = y0 = 10 ** 9
    x1 = y1 = -1
    for i, (p, q) in enumerate(zip(a, b)):
        if abs(p - q) > tol:
            n += 1
            x, y = i % w, i // w
            if x < x0:
                x0 = x
            if x > x1:
                x1 = x
            if y < y0:
                y0 = y
            if y > y1:
                y1 = y
    return n / max(1, len(a)), ([x0, y0, x1, y1] if n else None)


def _watch_frames(frames: Path, seconds: float, change: float, change_px: float, region,
                  window: bool, max_changes: int = 1, burst: int = 2,
                  monitor: int | None = None) -> dict | None:
    """盯屏：连续抓帧，只在画面变化时留帧，攒够变化次数（或到点）就停。

    跟原项目的 watch（陪看一段视频）是一套思路：一段窗口、少量帧、讲清「发生了什么」。
    区别是这里没有播放进度可跟，所以用两级指纹判定「变了」：
      ① 16×9 均值差（同 dedup 口径）抓整屏/布局变化
      ② 640×360 灰度逐像素差抓小变化（一行输出、一个弹窗），闪烁光标占比远低于阈值
    静止帧直接丢掉，不占盘也不占 token。
    """
    deadline = time.time() + seconds
    t0 = time.time()
    base_fp = None
    base_small = None
    kept = 0
    changes = 0
    peak = 0.0
    peak_px = 0.0
    after = None
    change_box = None
    boxes: dict[str, list[float]] = {}
    times: list[float] = []
    i = 0
    while time.time() < deadline:
        i += 1
        t_shot = time.time()
        path = frames / f"f_{i:04d}.png"
        res = _capture_shot(path, monitor=monitor, window=window)
        if res is None:
            return None
        if res.get("error"):
            return res
        if region:
            x, y, w, h = region
            if not _img_crop(path, x, y, w, h):
                return {"error": "裁剪失败（需要 Pillow 或 ImageMagick）"}
        fp = _fingerprint(path)
        small = _small_gray(path)
        if fp is None or small is None:
            path.unlink(missing_ok=True)
            continue
        if after is not None:
            kept += 1
            times.append(round(t_shot - t0, 1))
            if change_box:
                boxes[path.name] = change_box
            after -= 1
            if after <= 0:
                break
        elif base_fp is None:
            base_fp, base_small = fp, small
            kept += 1
            times.append(round(t_shot - t0, 1))
        else:
            diff = _mean_diff(base_fp, fp)
            frac, box = _diff_stats(base_small, small)
            peak = max(peak, diff)
            peak_px = max(peak_px, frac)
            if diff >= change or frac * 100 >= change_px:
                if change_box is None and box:
                    # 归一化到 0-1，跟分辨率无关
                    change_box = [round(box[0] / 640, 3), round(box[1] / 360, 3),
                                  round(box[2] / 640, 3), round(box[3] / 360, 3)]
                base_fp, base_small = fp, small
                kept += 1
                changes += 1
                times.append(round(t_shot - t0, 1))
                boxes[path.name] = change_box
                if changes >= max_changes:
                    after = burst
            else:
                path.unlink(missing_ok=True)
        time.sleep(max(0.0, 1.0 - (time.time() - t_shot)))
    return {"source": _PLATFORM, "mode": "watch", "frames": kept,
            "waited_s": round(time.time() - t0, 1), "changes": changes,
            "peak_diff": round(peak, 1), "peak_px_pct": round(peak_px * 100, 2),
            "changed": changes > 0, "change_box": change_box, "boxes": boxes,
            "frame_times": times}


def _backfill_times(manifest: Path, times: list[float]) -> int:
    """把宫格清单里的近似时间码换成 watch 实测的帧时刻。

    CLI 以为帧是等间隔的（fps=1），它的 t_start/t_end 是「秒」而不是帧号；
    watch 的帧间隔是 1-3 秒不等，所以按 CLI 的总时长把每格等比映射到帧区间，
    再换成真实时刻。注意 t_frame 是区间中点的时间，不是下标。
    """
    if not manifest.exists() or not times:
        return 0
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    cells = [c for s in data.get("sheets") or [] for c in s.get("cells") or []]
    total = max((float(c.get("t_end") or 0) for c in cells), default=0.0) or float(len(times))
    n = len(times)
    changed = 0
    for cell in cells:
        try:
            a = float(cell.get("t_start") or 0) * n / total
            b = float(cell.get("t_end") or 0) * n / total
        except (TypeError, ValueError, ZeroDivisionError):
            continue
        i = min(n - 1, max(0, int(round(a))))
        j = min(n - 1, max(i, int(round(b)) - 1))
        cell["t_start"] = times[i]
        cell["t_end"] = times[j + 1] if j + 1 < n else round(times[j] + 1.0, 2)
        changed += 1
    if changed:
        manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return changed


def _collapse_unique(frames: Path, info: dict, fps: float) -> list[float]:
    """Portal 抓的帧是硬链接（N 个名字、几份内容）：只留唯一的那几帧，返回它们的时刻。

    留下后帧号重排成 f_0001…，时间轴交给 _backfill_times 按实测时刻改写，
    这样 Portal 路径和 gnome watch 的语义完全一致，宫格也不会被上百张重复帧稀释。
    """
    names = sorted(p for p in frames.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png"))
    at = [int(i) for i in (info.get("unique_at") or [])]
    times = [round((i - 1) / max(1, fps), 2) for i in at]
    keep = [names[i - 1] for i in at if 0 < i <= len(names)]
    if not keep or len(keep) >= len(names):
        return times[: len(keep) or None]
    tmp = []
    for j, src in enumerate(keep, 1):
        dst = frames / f".u_{j:04d}{src.suffix}"
        os.replace(src, dst)
        tmp.append(dst)
    for p in names:
        p.unlink(missing_ok=True)
    for j, p in enumerate(tmp, 1):
        os.replace(p, frames / f"f_{j:04d}{p.suffix}")
    return times[: len(keep)]


def _boxes_from_frames(frames: Path) -> dict:
    """已抓好的帧两两对比，补出每帧的变化区域（Portal watch 用）。

    Portal 是流式采集，抓的时候不知道画面变在哪；帧已经去重了，
    事后对比相邻两帧就能得到和 gnome watch 一样的 change_box。
    这些帧本来就是「变了」的帧，所以只要有像素变化就记下包围盒。
    """
    boxes = {}
    prev = None
    for p in sorted(frames.iterdir()):
        if not p.is_file() or p.suffix.lower() not in (".png", ".jpg", ".jpeg"):
            continue
        cur = _small_gray(p)
        if cur is None:
            continue
        if prev is not None:
            _frac, box = _diff_stats(prev, cur)
            if box:
                boxes[p.name] = box
        prev = cur
    return boxes


def _monitors_mac() -> list[dict]:
    """macOS 显示器：system_profiler 只给数量/分辨率，抓取时用 screencapture -D 直接选屏。"""
    try:
        r = subprocess.run(["system_profiler", "SPDisplaysDataType", "-json"],
                           capture_output=True, text=True, timeout=60)
        data = json.loads(r.stdout or "{}")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    out = []
    for gpu in data.get("SPDisplaysDataType") or []:
        for d in gpu.get("spdisplays_ndrvs") or []:
            text = f"{d.get('spdisplays_resolution') or ''} {d.get('_spdisplays_resolution') or ''}"
            w = h = 0
            for tok in text.replace("x", " ").split():
                if tok.isdigit():
                    if not w:
                        w = int(tok)
                    elif not h:
                        h = int(tok)
                        break
            out.append({"index": len(out), "x": 0, "y": 0, "width": w, "height": h,
                        "exact": True, "name": d.get("_name")})
    return out


def _monitors_win() -> list[dict]:
    """Windows 显示器：.NET Screen::AllScreens，坐标是虚拟桌面上的真实像素。"""
    ps = ("Add-Type -AssemblyName System.Windows.Forms; $i=0; "
          "[System.Windows.Forms.Screen]::AllScreens | ForEach-Object { "
          "$b=$_.Bounds; \"$i $($b.X) $($b.Y) $($b.Width) $($b.Height) $($_.Primary)\"; $i++ }")
    try:
        r = subprocess.run([_powershell(), "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return []
    out = []
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        try:
            i, x, y, w, h = (int(v) for v in parts[:5])
        except ValueError:
            continue
        out.append({"index": i, "x": x, "y": y, "width": w, "height": h, "exact": True,
                    "primary": parts[5].lower() == "true" if len(parts) > 5 else False})
    return out


def _monitors() -> list[dict]:
    """当前平台的显示器列表（index/x/y/width/height/exact）。"""
    return _monitors_mac() if IS_MAC else (_monitors_win() if IS_WIN else [])


def _monitor_rect(index: int) -> tuple[list[int] | None, bool]:
    """显示器在截图坐标系里的矩形 [x, y, w, h]（读 GNOME DisplayConfig，不弹授权框）。

    第二个返回值是 exact：多屏缩放不一致时矩形是按逻辑排列推算的。
    """
    try:
        r = subprocess.run([_SYSTEM_PY, str(_HERE / "scripts" / "monitors.py"), "--index", str(index)],
                           capture_output=True, text=True, timeout=30, env=_clean_env())
        data = json.loads((r.stdout or "").strip() or "{}")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None, False
    mon = data.get("monitor")
    if not mon:
        return None, False
    return [int(mon["x"]), int(mon["y"]), int(mon["width"]), int(mon["height"])], bool(mon.get("exact", True))


def _screen(args: dict) -> dict:
    seconds = float(args.get("seconds") or 20)
    fps = float(args.get("fps") or 1)
    work = Path(args.get("out_dir") or (
        _SCRATCH / f"{time.strftime('%Y%m%d-%H%M%S')}_{os.getpid()}_screen"
    )).expanduser()
    frames = work / "frames"
    frames.mkdir(parents=True, exist_ok=True)
    for old in list(frames.glob("f_*.jpg")) + list(frames.glob("f_*.png")):
        old.unlink()

    region = None
    if args.get("region"):
        try:
            parts = [int(v) for v in str(args["region"]).replace(" ", ",").split(",") if v != ""]
        except ValueError:
            parts = []
        if len(parts) != 4:
            return {"success": False, "error": f'region 要 "x,y,w,h"，收到 {args["region"]!r}'}
        region = tuple(parts)

    # 指定显示器：Linux 整屏抓完按显示器矩形裁；macOS/Windows 在抓取时就选屏
    monitor = args.get("monitor")
    monitor_rect = None
    monitor_exact = True
    if monitor is not None:
        idx = int(monitor)
        if IS_LINUX:
            monitor_rect, monitor_exact = _monitor_rect(idx)
            if monitor_rect is None:
                return {"success": False, "error": f"找不到显示器 {monitor}（可用的见 monitors.py 输出）"}
            mx, my, mw, mh = monitor_rect
            if region:
                x, y, w, h = region
                region = (mx + x, my + y, min(w, mw), min(h, mh))
            else:
                region = (mx, my, mw, mh)
        else:
            mons = _monitors()
            if idx < 0 or idx >= len(mons):
                return {"success": False,
                        "error": f"找不到显示器 {monitor}（当前检测到 {len(mons)} 块）"}
            monitor_exact = bool(mons[idx].get("exact", True))

    # gnome-screenshot 每次约 1 秒，只适合低帧率；高帧率走 Portal 流（授权一次后静默）
    window = bool(args.get("window"))
    info = None
    watching = bool(args.get("watch"))
    # 高帧率 watch 走 Portal 流：采样密（12fps），攒够新画面就停；低帧率仍用逐张抓
    portal_ok = IS_LINUX and not window and monitor_rect is None
    fast_watch = watching and fps > 1.0 and portal_ok
    if watching and not fast_watch:
        info = _watch_frames(frames, seconds, float(args.get("change") or 6.0),
                             float(args.get("change_px") or 0.15), region, window,
                             int(args.get("watch_changes") or 1), monitor=monitor)
        watching = info is not None
    if info is None and (fps <= 1.0 or window or not portal_ok):
        info = _grab_shots(frames, seconds, fps, region, window, monitor)
    if info and info.get("error"):
        return {"success": False, "stage": "capture", "error": info["error"]}
    # 想换显示器/重新选屏时先删掉旧 token，下一次就会重新弹授权框
    if args.get("reset_token"):
        token_path = Path(os.path.expanduser("~/.hermes/video-storyboard/portal-token.json"))
        token_path.unlink(missing_ok=True)
        args["handshake_timeout"] = max(int(args.get("handshake_timeout") or 300), 120)
    if info is None:
        if not IS_LINUX:
            return {"success": False, "stage": "capture",
                    "error": f"{_PLATFORM} 上没有可用的抓屏方式"
                             + ("（需要系统自带的 screencapture）" if IS_MAC
                                else "（需要 PowerShell 可用的 .NET）" if IS_WIN else "")}
        grab = [
            _SYSTEM_PY, str(_HERE / "scripts" / "portal_grab.py"),
            "--seconds", str(seconds), "--fps", str(fps),
            "--width", str(int(args.get("width") or 1280)),
            "--height", str(int(args.get("height") or 720)),
            "--out", str(frames),
        ]
        if region:
            grab += ["--region", ",".join(str(v) for v in region)]
        if args.get("dedup") is not None:
            grab += ["--dedup", str(float(args["dedup"]))]
        if fast_watch:
            # 基线 + N 次变化就收工
            grab += ["--stop-after", str(int(args.get("watch_changes") or 1) + 1)]
            if args.get("dedup") is None:
                # 16×9 指纹的平均差很小（真实变化约 0.05–0.3），不能用 change 的 0–255 口径
                grab += ["--dedup", "0.05"]
        if args.get("cursor"):
            grab += ["--cursor", str(args["cursor"])]
        handshake = int(args.get("handshake_timeout") or 300)
        grab += ["--handshake-timeout", str(handshake)]

        r = subprocess.run(grab, capture_output=True, text=True,
                           timeout=handshake + seconds * 2 + 120)
        if r.returncode != 0:
            return {"success": False, "stage": "capture",
                    "error": f"抓屏失败（exit {r.returncode}）",
                    "detail": (r.stderr or "").strip()[-900:]}
        try:
            info = json.loads((r.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            info = {"raw": (r.stdout or "").strip()[-300:]}
        info["source"] = "portal"
        if fast_watch:
            times = _collapse_unique(frames, info, fps)
            boxes = _boxes_from_frames(frames)
            info.update({"watch": True, "kept": len(times), "changed": bool(boxes), "boxes": boxes,
                         "frame_times": times, "change_box": boxes.get(sorted(boxes)[-1]) if boxes else None})
            if args.get("change") is not None and args.get("dedup") is None:
                info["notice"] = "Portal 流式 watch 用 dedup 去重（默认 0.05）；change 只对 fps≤1 的 gnome 路径生效"

    args2 = {k: v for k, v in args.items()
             if k not in ("seconds", "region", "width", "height", "handshake_timeout", "out_dir",
                          "keep_frames", "dedup", "window", "screen_text", "text_frames",
                          "text_timeout", "cursor", "reset_token", "watch", "change", "change_px",
                          "watch_changes", "monitor")}
    # watch 的帧间隔不固定（gnome 逐张抓、Portal 只留唯一帧），CLI 先按 1fps 排列，
    # 出图后由 _backfill_times 用实测帧时刻改写时间码
    args2.update({"input": str(frames), "fps": 1 if watching else fps, "out_dir": str(work)})
    args2.setdefault("transcript", "off")  # 屏幕没有音轨
    out = _storyboard(args2)
    out["capture"] = info
    out["frames_dir"] = str(frames)
    if monitor_rect:
        out["capture"]["monitor"] = {"index": int(monitor), "rect": list(monitor_rect), "exact": monitor_exact}
    if watching and out.get("success") and out.get("manifest"):
        fixed = _backfill_times(Path(out["manifest"]), info.get("frame_times") or [])
        if fixed:
            out["capture"]["times_backfilled"] = fixed
    try:
        seen = set()
        total = 0
        for f in frames.glob("f_*"):
            st = f.stat()
            if st.st_ino in seen:  # 去重后的重复帧是硬链接，同一 inode 只算一次
                continue
            seen.add(st.st_ino)
            total += st.st_size
        out["capture"]["frames_mb"] = round(total / 1e6, 1)
    except OSError:
        pass
    if out.get("success") and args.get("screen_text") and not IS_LINUX:
        out["screen_text"] = {"error": f"OCR 目前只在 Linux 上可用（rapidocr 跑在 {_SYSTEM_PY}）"}
    if out.get("success") and args.get("screen_text") and IS_LINUX:
        ocr_out = work / "screen_text.json"
        cmd = [_SYSTEM_PY, str(_HERE / "scripts" / "screen_ocr.py"),
               "--input", str(frames), "--out", str(ocr_out),
               "--max", str(int(args.get("text_frames") or 4))]
        # watch 知道变化发生在哪块，让 OCR 对那块按原生分辨率再读一遍（小字更准）
        boxes = (info or {}).get("boxes") or {}
        if boxes:
            regions = work / "ocr_regions.json"
            regions.write_text(json.dumps(boxes), encoding="utf-8")
            cmd += ["--regions", str(regions)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, env=_clean_env(),
                               timeout=int(args.get("text_timeout") or 300))
            if r.returncode == 0 and ocr_out.exists():
                data = json.loads(ocr_out.read_text(encoding="utf-8"))
                out["screen_text"] = {
                    "path": str(ocr_out), "engine": data.get("engine"), "chars": data.get("chars"),
                    "zoomed": data.get("zoomed"),
                    "digest": _text_digest(data.get("frames", [])),
                    "frames": [{"file": f.get("file"), "text": f.get("text")}
                               for f in data.get("frames", [])],
                }
            else:
                out["screen_text"] = {"error": ((r.stderr or r.stdout or "").strip()[-400:])}
        except subprocess.TimeoutExpired:
            out["screen_text"] = {"error": "OCR 超时"}
    if out.get("success") and args.get("keep_frames") is False:
        shutil.rmtree(frames, ignore_errors=True)
        out["frames_dir"] = None
        out["capture"]["frames_cleaned"] = True
    return out


async def screen_storyboard(args, **kwargs):
    try:
        return tool_result(_screen(dict(args or {})))
    except subprocess.TimeoutExpired:
        return tool_result({"success": False, "error": "抓屏超时"})
    except Exception as exc:  # noqa: BLE001
        return tool_result({"success": False, "error": str(exc)})


async def video_storyboard_doctor(args, **kwargs):
    try:
        r = _run([_node(), str(_CLI_DIR / "bin" / "doctor.mjs")], int((args or {}).get("timeout") or 120))
        text = (r.stdout or "") + (("\n" + r.stderr) if r.stderr else "")
        screen = {"platform": _PLATFORM, "pillow": bool(_pil()), "imagemagick": _imagemagick()}
        if IS_MAC:
            screen["screencapture"] = shutil.which("screencapture") or "/usr/sbin/screencapture"
        elif IS_WIN:
            screen["powershell"] = shutil.which("powershell") or shutil.which("pwsh")
        else:
            screen["gnome_screenshot"] = shutil.which("gnome-screenshot")
            try:
                gi = subprocess.run([_SYSTEM_PY, "-c", "import gi; print('ok')"],
                                    capture_output=True, text=True, timeout=15)
                screen["system_python_gi"] = (gi.stdout or gi.stderr).strip()[:80]
            except Exception as exc:  # noqa: BLE001
                screen["system_python_gi"] = f"error: {exc}"
            screen["gst_pipewiresrc"] = bool(shutil.which("gst-inspect-1.0")) and subprocess.run(
                ["gst-inspect-1.0", "pipewiresrc"], capture_output=True, timeout=15).returncode == 0
            try:
                ocr = subprocess.run([_SYSTEM_PY, "-c", "import rapidocr_onnxruntime; print('ok')"],
                                     capture_output=True, text=True, timeout=60, env=_clean_env())
                screen["rapidocr"] = ((ocr.stdout or "") + (ocr.stderr or "")).strip()[-120:] or f"exit {ocr.returncode}"
            except Exception as exc:  # noqa: BLE001
                screen["rapidocr"] = f"error: {exc}"
        return tool_result({"success": r.returncode == 0, "report": text.strip()[:6000],
                            "screen_capture": screen})
    except Exception as exc:  # noqa: BLE001
        return tool_result({"success": False, "error": str(exc)})


_TOOLS = [
    (
        {
            "name": "video_storyboard",
            "description": (
                "Turn a video (path or URL) or a directory of frames into packed storyboard sheets "
                "+ a timestamp manifest. One cell per shot, cell size = cut density, few images "
                "instead of per-frame vision calls. Returns sheet image paths to read with "
                "vision_analyze and per-cell time ranges for citing."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "input": {"type": "string", "description": "视频路径 / http(s) 链接 / 帧目录（jpg,png,webp）"},
                    "frames": {"type": "integer", "description": "最多取多少帧（0 = 自动）"},
                    "max_sheets": {"type": "integer", "description": "最多出几张图"},
                    "strategy": {"type": "string", "enum": list(_STRATEGIES),
                                 "description": "尺寸策略，默认 auto"},
                    "from_s": {"type": "number", "description": "只看这一段：起始秒"},
                    "to_s": {"type": "number", "description": "只看这一段：结束秒"},
                    "segment": {"type": "number", "description": "按秒切段，每段单独出图"},
                    "budget": {"type": "integer", "description": "视觉 token 预算（默认 360000）"},
                    "transcript": {"type": "string", "enum": ["auto", "off"],
                                   "description": "是否配 ASR 台词（默认 auto；没有 ASR 端点时等价 off）"},
                    "transcript_file": {"type": "string", "description": "自带台词文件（srt/vtt/json），跳过 ASR"},
                    "detail": {"type": "string", "enum": list(_DETAILS), "description": "清单详细度"},
                    "pick": {"type": "string", "description": "取帧点 sharp|mid|thumb"},
                    "text_only": {"type": "boolean", "description": "只出文字清单，不出图"},
                    "fps": {"type": "number", "description": "input 是帧目录时的假定帧率（默认 1）"},
                    "out_dir": {"type": "string", "description": "产物目录（默认 scratch 下带时间戳）"},
                    "timeout": {"type": "integer", "description": "秒，默认 900"},
                    "threshold": {"type": "string",
                                  "description": "切点灵敏度：'auto' 或 0-255 数字（越小越灵敏）"},
                    "scan_gap": {"type": "number", "description": "切点最小间隔秒（0=不合并）"},
                    "integral": {"type": "boolean", "description": "长镜头内部补帧（默认开）"},
                    "integral_seconds": {"type": "number",
                                         "description": "补帧判据：相邻采样帧变化量，1-30，默认 6"},
                    "tier_map": {"type": "string",
                                 "description": "档位映射 JSON，如 '{\"1\":3,\"5\":4}'（格数→档位）"},
                    "burn": {"type": "string", "enum": ["index", "none"],
                             "description": "是否把格号烧进图（默认 index）"},
                    "dry_run": {"type": "boolean",
                                "description": "只算账：切点数+每档张数，不出图、不转写"},
                    "cell_range": {"type": "array", "items": {"type": "integer"},
                                   "description": "只出 [首格, 末格]（1 起）"},
                    "quality": {"type": "string", "enum": ["low", "medium", "high"],
                                "description": "链接下载清晰度（默认 medium）"},
                    "scan_height": {"type": "integer",
                                    "description": "扫描副本高度（0=按 quality 推）"},
                    "zoom_height": {"type": "integer", "description": "原流取帧高度，默认 1080"},
                    "cookies": {"type": "string",
                                "description": "cookies.txt 路径（登录墙视频用；或设环境变量 DSH_VIDEO_COOKIES）"},
                    "allow_anonymous": {"type": "boolean",
                                        "description": "允许无 cookie 匿名取流（默认 false）"},
                    "ocr": {"type": "boolean",
                            "description": "硬字幕 OCR 校正强制开关（不给=detail=high 才开）"},
                    "hotwords": {"type": "string", "description": "ASR 热词，空格分隔（如人名/术语）"},
                    "source_hash": {"type": "boolean", "description": "扫描缓存键带源哈希（内部用）"},
                    "batch": {"type": "number",
                              "description": "整片分段模式：按此秒数步长逐段出图+时间线表（长片用，优先于 from/to）"},
                    "no_snap": {"type": "boolean",
                                "description": "batch 时不把窗口边界吸附到切点（用固定钟表边界）"},
                },
                "required": ["input"],
            },
        },
        video_storyboard,
        "🎞️",
    ),
    (
        {
            "name": "screen_storyboard",
            "description": (
                "Capture the screen for N seconds, then pack it into storyboard sheets with "
                "timecodes. Cross-platform: Linux (XDG portal / PipeWire on GNOME & KDE Wayland, "
                "or gnome-screenshot), macOS (screencapture), Windows (PowerShell + .NET). On "
                "Linux the first run shows the desktop's screen picker and the choice is "
                "remembered. Use for 'watch what happens on my screen' tasks."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "seconds": {"type": "number", "description": "抓多少秒，默认 20"},
                    "fps": {"type": "number", "description": "每秒几帧，默认 1（变化剧烈可 2-4）"},
                    "region": {"type": "string", "description": "只看一块：x,y,w,h（采集流坐标）"},
                    "monitor": {"type": "integer",
                                "description": "只抓某块显示器（0 起）。Linux：整屏抓完按显示器物理矩形裁；"
                                               "macOS/Windows：抓取时直接选屏。和 region 叠加时 region 相对该显示器"},
                    "window": {"type": "boolean",
                               "description": "只抓当前焦点窗口（Linux: gnome-screenshot -w；macOS: 点一下要抓的窗口；"
                                              "Windows: 前台窗口）；高帧率时会被限到约 0.9fps"},
                    "width": {"type": "integer", "description": "抓取尺寸宽，默认 1280"},
                    "height": {"type": "integer", "description": "抓取尺寸高，默认 720"},
                    "handshake_timeout": {"type": "integer", "description": "等用户选屏的秒数，默认 300"},
                    "cursor": {"type": "string", "enum": ["embedded", "hidden", "metadata"],
                               "description": "光标是否画进画面：embedded（默认行为由系统定）/ hidden / metadata；仅 Linux Portal 路径"},
                    "reset_token": {"type": "boolean",
                                    "description": "丢掉已授权的选屏 token，下次重新弹授权框（换显示器/重新选屏时用）"},
                    "max_sheets": {"type": "integer", "description": "最多出几张图"},
                    "strategy": {"type": "string", "enum": list(_STRATEGIES)},
                    "budget": {"type": "integer", "description": "视觉 token 预算"},
                    "detail": {"type": "string", "enum": list(_DETAILS)},
                    "text_only": {"type": "boolean", "description": "只出文字清单，不出图"},
                    "keep_frames": {"type": "boolean",
                                    "description": "是否保留抓到的原始帧，默认 true；false 则生成宫格后删除（长录屏省盘）"},
                    "dedup": {"type": "number",
                              "description": "抓帧时去重的相似阈值（16×9 指纹平均差 0-255），默认 2.0，0 = 关闭；"
                                             "相同画面只编码一次（时间轴仍完整）"},
                    "watch": {"type": "boolean",
                              "description": "盯屏模式：一直抓，直到画面变化（或 seconds 到点）才返回；静止帧直接丢掉，"
                                             "只保留变化的那几帧，省盘省 token。Linux 上 fps>1 时自动走 Portal 流式采集"
                                             "（采样密、攒够变化就提前停），其余情况逐张抓"},
                    "change": {"type": "number",
                               "description": "watch 的粗判定阈值（16×9 指纹平均差 0-255），默认 6；越小越敏感。"
                                              "只对逐张抓帧路径生效，Portal 流式路径用 dedup"},
                    "change_px": {"type": "number",
                                  "description": "watch 的细判定阈值（640×360 灰度里有差异的像素百分比），默认 0.15；"
                                                 "一行输出约 0.3，闪烁光标远低于此"},
                    "watch_changes": {"type": "integer",
                                      "description": "watch 攒够几次变化才返回，默认 1（想连着看多段就调大）"},
                    "screen_text": {"type": "boolean",
                                    "description": "对抓到的帧做 OCR，把屏幕上的文字一起返回（慢，约 5s/帧）"},
                    "text_frames": {"type": "integer", "description": "OCR 最多读几帧，默认 4"},
                    "out_dir": {"type": "string", "description": "产物目录（默认 scratch 下带时间戳）"},
                },
            },
        },
        screen_storyboard,
        "🎞️",
    ),
    (
        {
            "name": "video_storyboard_doctor",
            "description": "Check the storyboard CLI's environment: ffmpeg/ffprobe, yt-dlp, ASR endpoint, cache dir.",
            "parameters": {"type": "object", "properties": {"timeout": {"type": "integer"}}},
        },
        video_storyboard_doctor,
        "🎞️",
    ),
    # ---- 原项目其余工具（重做时丢失，现恢复）。参数名与上游 tool-spec.js 对齐（蛇形）。 ----
    (
        {
            "name": "video_probe",
            "description": (
                "只读容器头，不下载、不出图：时长/分辨率/音轨/字幕轨。链接只解析直链不下载。"
                "决定要不要分段、要不要取帧前先用它，便宜几毫秒。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "input": {"type": "string", "description": "视频路径或 http(s) 链接"},
                    "cookies": {"type": "string", "description": "cookies.txt 路径（链接用）"},
                    "allow_anonymous": {"type": "boolean", "description": "允许匿名解析链接（默认 false）"},
                },
                "required": ["input"],
            },
        },
        video_probe,
        "🎞️",
    ),
    (
        {
            "name": "video_help",
            "description": (
                "视频工具手册按需取：token 成本 / 六种策略 / 档位 / 切点 / 文字清单 / 链接 / 顺序 / 字幕。"
                "零图片 token，不碰视频。参数含义或价格不确定时读它，不要猜。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string",
                              "description": "cost | strategy | tiers | cuts | text | links | order | subtitles | index | danmaku；不给 = 全部"},
                },
            },
        },
        video_help,
        "🎞️",
    ),
    (
        {
            "name": "video_locate",
            "description": (
                "在转写里搜一句话（模糊匹配），返回带时间码的台词行。没有现成转写时自动补跑一次"
                "（复用全套配置并缓存）。纯文本，不出图。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "input": {"type": "string", "description": "视频路径或链接"},
                    "query": {"type": "string", "description": "要找的台词短语（模糊）"},
                    "from": {"type": "number", "description": "只搜此秒之后"},
                    "to": {"type": "number", "description": "只搜此秒之前"},
                    "max": {"type": "number", "description": "最多返回条数 1-20，默认 5"},
                    "transcript_file": {"type": "string", "description": "自带 srt/vtt/json 转写，跳过 ASR"},
                    "cookies": {"type": "string", "description": "cookies.txt 路径（链接用）"},
                    "allow_anonymous": {"type": "boolean", "description": "允许匿名取流（默认 false）"},
                    "timeout": {"type": "integer", "description": "秒，默认 900"},
                },
                "required": ["input", "query"],
            },
        },
        video_locate,
        "🎞️",
    ),
    (
        {
            "name": "video_zoom",
            "description": (
                "把一个短窗口按高清重读一遍：一张大格图（默认 6 格），人脸/字幕/屏上文字能看清，"
                "16 格全景看不清时用它。给 from/to 或上次分镜的 cell_id；链接模式自动取高清原流。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "input": {"type": "string", "description": "视频路径或链接"},
                    "from": {"type": "number", "description": "窗口起始秒（无 cell_id 时必填）"},
                    "to": {"type": "number", "description": "窗口结束秒（无 cell_id 时必填）"},
                    "cell_id": {"type": "integer", "description": "上次 video_storyboard 打出的格号"},
                    "scan_gap": {"type": "number", "description": "切点最小间隔秒"},
                    "integral": {"type": "boolean", "description": "长镜头内补帧（默认开）"},
                    "integral_seconds": {"type": "number", "description": "补帧判据 1-30，默认 6"},
                    "max_frames": {"type": "integer", "description": "窗口内帧数，默认 9，上限 48"},
                    "tier_map": {"type": "string", "description": "档位映射 JSON"},
                    "max_sheets": {"type": "integer", "description": "最多出几张图，默认 1"},
                    "strategy": {"type": "string", "enum": ["full", "standard", "compact", "native", "skim", "brief"],
                                 "description": "尺寸策略，默认 full"},
                    "cut_floor": {"type": "integer", "description": "切点灵敏度 0-255（默认 80）"},
                    "pick": {"type": "string", "enum": ["sharp", "mid", "thumb"], "description": "取帧点位"},
                    "burn": {"type": "string", "enum": ["index", "none"], "description": "格号烧录（默认 index）"},
                    "transcript": {"type": "string", "enum": ["auto", "off"], "description": "是否配台词"},
                    "transcript_file": {"type": "string", "description": "自带转写文件"},
                    "detail": {"type": "string", "enum": list(_DETAILS), "description": "清单详细度"},
                    "quality": {"type": "string", "enum": ["low", "medium", "high"], "description": "下载清晰度"},
                    "zoom_height": {"type": "integer", "description": "原流高度，默认 1080"},
                    "scan_height": {"type": "integer", "description": "扫描副本高度，默认 360"},
                    "ocr": {"type": "boolean", "description": "硬字幕 OCR 强制开关"},
                    "hotwords": {"type": "string", "description": "ASR 热词，空格分隔"},
                    "cookies": {"type": "string", "description": "cookies.txt 路径"},
                    "allow_anonymous": {"type": "boolean", "description": "允许匿名取流"},
                    "source_hash": {"type": "boolean", "description": "扫描缓存键带源哈希"},
                    "out_dir": {"type": "string", "description": "产物目录"},
                    "timeout": {"type": "integer", "description": "秒，默认 600"},
                },
                "required": ["input"],
            },
        },
        video_zoom,
        "🎞️",
    ),
    (
        {
            "name": "video_index",
            "description": (
                "B站视频的官方雪碧图索引：不下载、不解码，直接把分 P 的缩略图墙拉回来出图，"
                "带时间映射表。只支持 BV 号/链接。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "input": {"type": "string", "description": "BV 号或 bilibili.com/video/BV… 链接"},
                    "page": {"type": "integer", "description": "第几 P（1 起，默认 1）"},
                    "all_parts": {"type": "boolean", "description": "全部分 P 都索引（优先于 page）"},
                    "max_gap_sec": {"type": "number", "description": "最差采样间隔超过此秒数时警告，默认 10"},
                    "out_dir": {"type": "string", "description": "产物目录"},
                    "timeout": {"type": "integer", "description": "秒，默认 300"},
                },
                "required": ["input"],
            },
        },
        video_index,
        "🎞️",
    ),
    (
        {
            "name": "video_danmaku",
            "description": (
                "读 B站弹幕并合并分类：高频梗组 + 长条内容行 + 时间分布。只支持 BV 号/链接，纯文本不下载。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "input": {"type": "string", "description": "BV 号或 bilibili.com/video/BV… 链接"},
                    "page": {"type": "integer", "description": "第几 P（1 起，默认 1）"},
                    "top_short": {"type": "integer", "description": "高频组列多少（默认 20，0=不列）"},
                    "min_chars": {"type": "integer", "description": "长条内容行最短字数（默认 10）"},
                    "max_long": {"type": "integer", "description": "长条内容行最多列多少（默认 60）"},
                    "filter_ads": {"type": "boolean", "description": "过滤广告弹幕（默认开）"},
                },
                "required": ["input"],
            },
        },
        video_danmaku,
        "🎞️",
    ),
    (
        {
            "name": "video_subtitles",
            "description": (
                "硬字幕条：把画面底部字幕带逐条裁下来拼成一条时间码图，配可读的字幕行与时间一一对应。"
                "读视频里的烧录字幕用它（或验证 ASR 对台词的核对）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "input": {"type": "string", "description": "视频路径或链接"},
                    "from": {"type": "number", "description": "起始秒（默认 0）"},
                    "to": {"type": "number", "description": "结束秒（不给=读到 max_strips 为止）"},
                    "max_strips": {"type": "integer", "description": "最多几条（默认 24）"},
                    "step_sec": {"type": "number", "description": "条间步长秒（默认 3）"},
                    "times": {"type": "array", "items": {"type": "number"},
                              "description": "精确时间点列表（优先于 from/to/step）"},
                    "band": {"type": "array", "items": {"type": "number"},
                             "description": "字幕带 [y0,y1] 帧高占比（默认自动检测，兜底 0.82-0.98）"},
                    "cookies": {"type": "string", "description": "cookies.txt 路径"},
                    "allow_anonymous": {"type": "boolean", "description": "允许匿名取流"},
                    "out_dir": {"type": "string", "description": "产物目录"},
                    "timeout": {"type": "integer", "description": "秒，默认 600"},
                },
                "required": ["input"],
            },
        },
        video_subtitles,
        "🎞️",
    ),
]


def register(ctx) -> None:
    for schema, handler, emoji in _TOOLS:
        ctx.register_tool(
            name=schema["name"],
            toolset=TOOLSET,
            schema=schema,
            handler=handler,
            is_async=True,
            emoji=emoji,
        )
