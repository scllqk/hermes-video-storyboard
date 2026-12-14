#!/usr/bin/python3
"""portal_grab.py - grab N seconds of the screen into JPEG frames.

GNOME/KDE Wayland has no plain screenshot tool that works without a portal;
this drives xdg-desktop-portal ScreenCast over D-Bus (python3-gi), pulls the
stream through PipeWire into GStreamer, and pipes raw RGB into ffmpeg which
writes numbered JPEGs.  The first run pops the desktop's screen picker; the
returned restore_token is cached so later runs are silent.

Must run under the system python (/usr/bin/python3) - the Hermes venv has no gi.

Exit codes: 0 ok, 1 missing deps, 2 user cancelled, 3 stream died,
4 portal handshake failed, 5 bad region, 6 no ScreenCast backend,
7 no session D-Bus, 8 screen picker timed out.
"""

import argparse
import json
import os
import secrets
import select
import shutil
import signal
import subprocess
import sys

PORTAL = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST = "org.freedesktop.portal.ScreenCast"
SOURCE_MONITOR = 1
PERSIST_PERMANENT = 2

# 16×9 的 V（max(R,G,B)）指纹，和 dsh-video-storyboard 的 scan.js 用同一个口径：
# 每格取均值，帧间用平均绝对差（0–255）比较。它的 MIN_CUT_SCORE=12 是"换镜头"的量级，
# 所以"没变"必须远低于 12 —— 默认 2.0（可用 --dedup 调，0 = 关闭）。
FP_W, FP_H = 16, 9
DEDUP_DEFAULT = 2.0


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def fail(code, msg):
    log(f"[portal] ERROR {msg}")
    sys.exit(code)


def token(prefix):
    return f"{prefix}_{secrets.token_hex(8)}"


class Portal:
    def __init__(self, GLib, Gio):
        self.GLib, self.Gio = GLib, Gio
        try:
            self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as e:
            fail(7, f"连不上桌面会话的 D-Bus: {e.message}")
        self.sender = self.bus.get_unique_name()[1:].replace(".", "_")
        self.loop = GLib.MainLoop()

    def get_property(self, name):
        try:
            reply = self.bus.call_sync(
                PORTAL, PORTAL_PATH, "org.freedesktop.DBus.Properties", "Get",
                self.GLib.Variant("(ss)", (SCREENCAST, name)),
                self.GLib.VariantType.new("(v)"), self.Gio.DBusCallFlags.NONE, 5000, None,
            )
            return reply.unpack()[0]
        except self.GLib.Error as e:
            fail(6, f"ScreenCast.{name} 不可用: {e.message}")

    def call(self, method, signature, args=(), options=None, timeout=300):
        GLib, Gio = self.GLib, self.Gio
        req_token = token(method.lower())
        request_options = dict(options or {}, handle_token=GLib.Variant("s", req_token))
        params = GLib.Variant(signature, (*args, request_options))
        path = f"/org/freedesktop/portal/desktop/request/{self.sender}/{req_token}"
        box = {"done": False, "code": None, "results": None, "error": None}

        def on_response(_conn, _sender, _obj, _iface, _sig, prm):
            code, results = prm.unpack()
            box.update(done=True, code=code, results=results)
            self.loop.quit()

        sub = self.bus.signal_subscribe(
            PORTAL, "org.freedesktop.portal.Request", "Response", path, None,
            Gio.DBusSignalFlags.NO_MATCH_RULE, on_response,
        )

        def on_timeout():
            box["error"] = "timeout"
            self.loop.quit()
            return False

        timer = GLib.timeout_add_seconds(timeout, on_timeout)
        try:
            ret = self.bus.call_sync(
                PORTAL, PORTAL_PATH, SCREENCAST, method, params,
                GLib.VariantType.new("(o)"), Gio.DBusCallFlags.NONE, 5000, None,
            )
            returned = ret.unpack()[0]
        except GLib.Error as e:
            self.bus.signal_unsubscribe(sub)
            GLib.source_remove(timer)
            fail(4, f"{method} 调用失败: {e.message}")

        if returned != path:
            self.bus.signal_unsubscribe(sub)
            sub = self.bus.signal_subscribe(
                PORTAL, "org.freedesktop.portal.Request", "Response", returned, None,
                Gio.DBusSignalFlags.NO_MATCH_RULE, on_response,
            )
        self.loop.run()
        if not box["error"]:
            GLib.source_remove(timer)
        self.bus.signal_unsubscribe(sub)

        if box["error"]:
            if method == "Start":
                fail(8, f"Start 超时（{timeout}s）：桌面上的选屏框一直没被确认（需要人点「共享」）")
            fail(4, f"{method} 超时（{timeout}s）")
        if box["code"] != 0:
            fail(2 if box["code"] == 1 else 4, f"{method} 被拒绝（Response code={box['code']}）")
        return box["results"] or {}

    def open_pipewire_remote(self, session):
        GLib, Gio = self.GLib, self.Gio
        try:
            reply, fds = self.bus.call_with_unix_fd_list_sync(
                PORTAL, PORTAL_PATH, SCREENCAST, "OpenPipeWireRemote",
                GLib.Variant("(oa{sv})", (session, {})),
                GLib.VariantType.new("(h)"),
                Gio.DBusCallFlags.NONE, 5000, None, None,
            )
            if fds is not None:
                return fds.get(reply.unpack()[0])
        except GLib.Error as e:
            fail(4, f"OpenPipeWireRemote 失败: {e.message}")
        fail(4, "OpenPipeWireRemote 没有返回文件描述符")

    def close_session(self, session):
        try:
            self.bus.call_sync(
                PORTAL, str(session), "org.freedesktop.portal.Session", "Close", None,
                self.GLib.VariantType.new("()"), self.Gio.DBusCallFlags.NONE, 2000, None,
            )
        except Exception:  # noqa: BLE001 - closing is best effort
            pass


def check_deps():
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
    except Exception as e:  # noqa: BLE001
        fail(1, f"缺 python3-gi: {e}（sudo apt install python3-gi）")
    try:
        out = subprocess.run(["gst-inspect-1.0", "pipewiresrc"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
        if out.returncode != 0:
            fail(1, "gst 里没有 pipewiresrc（sudo apt install gstreamer1.0-pipewire）")
    except FileNotFoundError:
        fail(1, "找不到 gst-inspect-1.0（sudo apt install gstreamer1.0-tools）")
    return Gio, GLib, b"target-object" in out.stdout


def frame_layout(width, height):
    row_bytes = width * 3
    stride = (row_bytes + 3) & ~3
    return row_bytes, stride, row_bytes * height, stride * height


def strip_padding(raw, row_bytes, stride, height):
    if stride == row_bytes:
        return raw
    return b"".join(raw[y * stride:y * stride + row_bytes] for y in range(height))


def make_cells(width, height):
    """16×9 指纹每格要采样的字节偏移（每格 4×4 个采样点）。"""
    cells = []
    for gy in range(FP_H):
        y0, y1 = gy * height // FP_H, (gy + 1) * height // FP_H
        step_y = max(1, (y1 - y0) // 4)
        for gx in range(FP_W):
            x0, x1 = gx * width // FP_W, (gx + 1) * width // FP_W
            step_x = max(1, (x1 - x0) // 4)
            cells.append([(y * width + x) * 3
                          for y in range(y0, y1, step_y)
                          for x in range(x0, x1, step_x)])
    return cells


def fingerprint(buf, cells):
    """16×9 的 V 均值指纹（0–255）。只读缓冲，不改内容。"""
    fp = []
    for offs in cells:
        s = 0
        for o in offs:
            r, g, b = buf[o], buf[o + 1], buf[o + 2]
            s += r if (r >= g and r >= b) else (g if g >= b else b)
        fp.append(s // len(offs))
    return fp


def load_token(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh).get("restore_token")
    except (OSError, ValueError):
        return None


def save_token(path, value):
    if not value:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"restore_token": value}, fh)
        os.chmod(path, 0o600)
    except OSError as e:
        log(f"[portal] 保存 restore_token 失败: {e}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=20)
    ap.add_argument("--fps", type=float, default=1)
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--height", type=int, default=720)
    ap.add_argument("--region", default="")
    ap.add_argument("--cursor", default="", choices=("", "embedded", "hidden", "metadata"),
                    help="光标是否画进画面（仅 Portal 路径；空 = 用 GNOME 默认）")
    ap.add_argument("--out", required=True, help="JPEG 帧目录")
    ap.add_argument("--quality", type=int, default=3)
    ap.add_argument("--dedup", type=float, default=DEDUP_DEFAULT,
                    help="帧间相似阈值（16×9 指纹的平均差，0–255；0 = 关闭去重），默认 %(default)s")
    ap.add_argument("--stop-after", type=int, default=0,
                    help="攒够 N 个唯一画面就停（watch 用：静态画面不空等满 --seconds；需要 --dedup > 0）")
    ap.add_argument("--token-path", default=os.path.expanduser("~/.hermes/video-storyboard/portal-token.json"))
    ap.add_argument("--handshake-timeout", type=int, default=300)
    args = ap.parse_args()

    Gio, GLib, supports_target_object = check_deps()
    os.makedirs(args.out, exist_ok=True)
    p = Portal(GLib, Gio)
    version = p.get_property("version")
    if not (p.get_property("AvailableSourceTypes") & SOURCE_MONITOR):
        fail(6, "ScreenCast 后端不支持共享显示器")

    res = p.call("CreateSession", "(a{sv})",
                 options={"session_handle_token": GLib.Variant("s", token("sess"))}, timeout=15)
    session = res["session_handle"]
    try:
        capture(p, session, args, version, supports_target_object)
    finally:
        p.close_session(session)


def capture(p, session, args, version, supports_target_object):
    GLib = p.GLib
    opts = {"types": GLib.Variant("u", SOURCE_MONITOR)}
    # cursor_mode: 1=不抓光标 2=画进画面 4=单独元数据（规格 v2 起）
    cursor = getattr(args, "cursor", "") or ""
    if cursor:
        opts["cursor_mode"] = GLib.Variant("u", {"hidden": 1, "embedded": 2, "metadata": 4}[cursor])
    if version >= 4:
        opts["persist_mode"] = GLib.Variant("u", PERSIST_PERMANENT)
        restore = load_token(args.token_path)
        if restore:
            opts["restore_token"] = GLib.Variant("s", restore)
    p.call("SelectSources", "(oa{sv})", (session,), opts, timeout=20)
    log("[portal] 等选屏确认（首次会弹框）…")
    res = p.call("Start", "(osa{sv})", (session, ""), timeout=args.handshake_timeout)
    streams = res.get("streams") or []
    if not streams:
        fail(4, "Portal 没有返回采集流")
    node = streams[0][0]
    props = streams[0][1] or {}
    size = props.get("size")
    stream_w, stream_h = (int(size[0]), int(size[1])) if size else (0, 0)
    if res.get("restore_token"):
        save_token(args.token_path, res["restore_token"])

    serial = props.get("pipewire-serial")
    target = f"target-object={serial}" if supports_target_object and serial is not None else f"path={node}"

    fps = max(0.1, float(args.fps))
    fps_int = max(1, int(round(fps)))
    width, height = int(args.width), int(args.height)
    want = max(1, int(round(args.seconds * fps)))
    dedup = max(0.0, float(args.dedup))

    region = None
    if args.region.strip():
        try:
            parts = [int(v) for v in args.region.replace(" ", ",").split(",") if v != ""]
        except ValueError:
            parts = []
        if len(parts) != 4:
            fail(5, f'region 要 "x,y,w,h"，收到 {args.region!r}')
        region = tuple(parts)

    crop = ""
    if region:
        x, y, w, h = region
        if not stream_w or not stream_h:
            fail(5, "Portal 流没有提供尺寸，无法按区域裁剪")
        if min(x, y) < 0 or min(w, h) <= 0 or x + w > stream_w or y + h > stream_h:
            fail(5, f"region {x},{y},{w},{h} 超出采集范围 {stream_w}x{stream_h}")
        crop = (f"videoscale ! video/x-raw,width={stream_w},height={stream_h} ! "
                f"videocrop left={x} right={stream_w - x - w} top={y} bottom={stream_h - y - h} ! ")

    pw_fd = p.open_pipewire_remote(session)
    pipeline = (
        f"pipewiresrc {target} fd={pw_fd} keepalive-time=250 ! "
        f"videorate ! video/x-raw,framerate={fps_int}/1 ! videoconvert ! "
        f"{crop}"
        f"videoscale add-borders=true ! "
        f"video/x-raw,format=RGB,width={width},height={height} ! fdsink fd=1"
    )
    gst = subprocess.Popen(["gst-launch-1.0", "-q"] + pipeline.split(),
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, pass_fds=(pw_fd,))
    os.close(pw_fd)

    unique_dir = os.path.join(args.out, ".unique")
    if dedup > 0:
        os.makedirs(unique_dir, exist_ok=True)
        for name in os.listdir(unique_dir):
            os.unlink(os.path.join(unique_dir, name))
        pattern = os.path.join(unique_dir, "u_%04d.jpg")
    else:
        pattern = os.path.join(args.out, "f_%04d.jpg")

    ffmpeg = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-framerate", str(fps_int),
         "-i", "-", "-q:v", str(args.quality), pattern],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )

    row_bytes, stride, frame_bytes, frame_raw = frame_layout(width, height)
    buf = memoryview(bytearray(frame_raw))
    cells = make_cells(width, height) if dedup > 0 else None
    last_fp = None
    mapping = []       # 第 i 个采集帧 → 第几个唯一帧（1 起）
    diffs = []
    filled = 0
    got = 0
    stop = {"flag": False}

    def on_signal(*_):
        stop["flag"] = True
        for proc in (gst, ffmpeg):
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)

    try:
        while got < want and not stop["flag"]:
            try:
                ready, _, _ = select.select([gst.stdout], [], [], 1.0)
            except (OSError, ValueError):
                break
            if not ready:
                continue
            n = os.readv(gst.stdout.fileno(), [buf[filled:]])
            if not n:
                break
            filled += n
            if filled < frame_raw:
                continue
            if dedup > 0:
                fp = fingerprint(buf, cells)
                if last_fp is not None:
                    diff = sum(abs(a - b) for a, b in zip(fp, last_fp)) / len(fp)
                    diffs.append(diff)
                    if diff < dedup:
                        mapping.append(mapping[-1])
                        filled = 0
                        got += 1
                        continue
                mapping.append((mapping[-1] + 1) if mapping else 1)
                last_fp = fp
            try:
                ffmpeg.stdin.write(strip_padding(buf, row_bytes, stride, height))
            except BrokenPipeError:
                break
            filled = 0
            got += 1
            # 够 N 个唯一画面就收工（在写完这帧之后判断，别丢触发的那一帧）
            if args.stop_after and dedup > 0 and mapping and mapping[-1] >= args.stop_after:
                break
    finally:
        for proc in (gst,):
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                proc.kill()
        try:
            ffmpeg.stdin.close()
            ffmpeg.wait(timeout=10)
        except Exception:  # noqa: BLE001
            ffmpeg.kill()

    if dedup > 0 and mapping:
        linked = 0
        for i, u in enumerate(mapping, 1):
            src = os.path.join(unique_dir, "u_%04d.jpg" % u)
            dst = os.path.join(args.out, "f_%04d.jpg" % i)
            try:
                if os.path.exists(dst):
                    os.unlink(dst)
                os.link(src, dst)
                linked += 1
            except OSError as e:
                log(f"[portal] 链接帧失败 {i}->{u}: {e}")
        shutil.rmtree(unique_dir, ignore_errors=True)

    if got == 0:
        err = (gst.stderr.read() or b"").decode("utf-8", "replace").strip()
        fail(3, f"没收到任何帧（gst exit {gst.returncode}）{err[-400:]}")
    unique = len(set(mapping)) if dedup > 0 and mapping else got
    unique_at = []
    for i, u in enumerate(mapping, 1):
        if u > len(unique_at):
            unique_at.append(i)          # 第 u 个唯一画面第一次出现在第几帧（1 起）
    out = {"frames": got, "width": width, "height": height,
           "stream": [stream_w, stream_h], "region": list(region) if region else None,
           "seconds": round(got / fps_int, 2), "out": args.out,
           "unique": unique, "dedup_saved": got - unique, "fps": fps_int,
           "unique_at": unique_at, "stopped_early": bool(args.stop_after and got < want)}
    if diffs:
        ordered = sorted(diffs)
        out["dedup_median"] = round(ordered[len(ordered) // 2], 2)
        out["dedup_p90"] = round(ordered[int(len(ordered) * 0.9) - 1 if len(ordered) > 1 else 0], 2)
    print(json.dumps(out))


if __name__ == "__main__":
    sys.exit(main())
