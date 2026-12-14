#!/usr/bin/python3
"""monitors.py - list the connected monitors and their physical pixel rects.

Reads GNOME's DisplayConfig over D-Bus (no authorization prompt, unlike the
Portal) and prints JSON:

    [{"index": 0, "connector": "DP-2", "product": "G7u Pro", "scale": 2.0,
      "primary": true, "x": 0, "y": 0, "width": 3840, "height": 2160,
      "logical": [0, 0, 1920, 1080]}]

`x/y/width/height` are in the screenshot's pixel space (the physical
framebuffer), so a full-desktop capture can be cropped with them.

Mixed DPI: when every monitor shares one scale the origin is exact
(`logical_x * scale`).  With different scales GNOME's logical space no
longer maps linearly to the framebuffer, so the rects are laid out
sequentially following the logical arrangement (exact for the usual
edge-aligned setups) and `exact` is reported as false - callers should
check that the crop really fits inside the screenshot.
"""

import argparse
import json
import sys


def physical_layout(monitors):
    """[{"x","y","scale","width","height"}] → 同样的列表，补上物理矩形和 exact 标记。

    单一缩放时 origin = logical * scale（精确）；缩放混用时按逻辑排列顺序
    把实际尺寸依次铺开：先按逻辑 y 分行，行内按 x 从左到右，行间从上到下。
    """
    if not monitors:
        return []
    if len({round(float(m["scale"]), 3) for m in monitors}) == 1:
        s = monitors[0]["scale"]
        return [{**m, "x": round(m["x"] * s), "y": round(m["y"] * s), "exact": True} for m in monitors]

    rows = []
    for m in sorted(monitors, key=lambda m: (m["y"], m["x"])):
        bottom = m["y"] + m["height"] / m["scale"]
        if rows and m["y"] < rows[-1]["bottom"]:
            rows[-1]["items"].append(m)
            rows[-1]["bottom"] = max(rows[-1]["bottom"], bottom)
        else:
            rows.append({"bottom": bottom, "items": [m]})
    out, py = [], 0
    for row in rows:
        px = 0
        for m in sorted(row["items"], key=lambda m: m["x"]):
            out.append({**m, "x": px, "y": py, "exact": False})
            px += round(m["width"])
        py += max(round(m["height"]) for m in row["items"])
    return sorted(out, key=lambda m: m["index"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", type=int, default=None, help="只输出这一块显示器的矩形")
    args = ap.parse_args()

    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio

    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    px = Gio.DBusProxy.new_sync(
        bus, Gio.DBusProxyFlags.NONE, None,
        "org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig",
        "org.gnome.Mutter.DisplayConfig", None)
    state = px.call_sync("GetCurrentState", None, Gio.DBusCallFlags.NONE, -1, None).unpack()
    hw_monitors, logical = state[1], state[2]

    # 硬件显示器 → 当前模式尺寸
    sizes = {}
    for spec, modes, _props in hw_monitors:
        connector = spec[0]
        cur = None
        for mode in modes:
            mid, w, h = mode[0], mode[1], mode[2]
            props = mode[6] if len(mode) > 6 else {}
            if props.get("is-current"):
                cur = (w, h)
                break
        if cur is None and modes:
            cur = (modes[0][1], modes[0][2])
        sizes[connector] = cur or (0, 0)

    out = []
    for i, lm in enumerate(logical):
        x, y, scale, _transform, primary = lm[0], lm[1], lm[2], lm[3], lm[4]
        connectors = [c[0] for c in (lm[5] or [])]
        w, h = sizes.get(connectors[0], (0, 0)) if connectors else (0, 0)
        out.append({
            "index": i, "connector": connectors[0] if connectors else None,
            "scale": scale, "primary": bool(primary),
            "x": x, "y": y, "width": w, "height": h,
            "logical": [x, y, round(w / scale) if scale else w, round(h / scale) if scale else h],
        })
    out = physical_layout(out)

    if args.index is not None:
        pick = [m for m in out if m["index"] == args.index]
        print(json.dumps({"ok": bool(pick), "monitor": pick[0] if pick else None,
                          "available": out}, ensure_ascii=False))
    else:
        print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
