"""纯函数单测（stdlib unittest，不依赖 pytest）。

    python3 -m unittest discover -s <plugin>/tests -v
"""

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1] / "__init__.py"
sys.path.insert(0, "<hermes-agent>")
_spec = importlib.util.spec_from_file_location("video_storyboard_plugin", PLUGIN)
vs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vs)

_mspec = importlib.util.spec_from_file_location("monitors_script", PLUGIN.parent / "scripts" / "monitors.py")
monitors = importlib.util.module_from_spec(_mspec)
_mspec.loader.exec_module(monitors)


class MonitorLayoutTest(unittest.TestCase):
    def _m(self, index, x, y, scale, w, h):
        return {"index": index, "x": x, "y": y, "scale": scale, "width": w, "height": h}

    def test_empty(self):
        self.assertEqual(monitors.physical_layout([]), [])

    def test_single_hidpi_is_exact(self):
        got = monitors.physical_layout([self._m(0, 0, 0, 2.0, 3840, 2160)])
        self.assertEqual([got[0]["x"], got[0]["y"], got[0]["width"], got[0]["height"]], [0, 0, 3840, 2160])
        self.assertTrue(got[0]["exact"])

    def test_uniform_scale_side_by_side(self):
        got = monitors.physical_layout([self._m(0, 0, 0, 1.0, 1920, 1080),
                                        self._m(1, 1920, 0, 1.0, 2560, 1440)])
        self.assertEqual([(m["x"], m["y"]) for m in got], [(0, 0), (1920, 0)])
        self.assertTrue(all(m["exact"] for m in got))

    def test_mixed_scale_side_by_side_is_sequential(self):
        # 4K@2（逻辑 1920 宽）在左，1080p@1 在右：物理上第二块应从 3840 开始
        got = monitors.physical_layout([self._m(0, 0, 0, 2.0, 3840, 2160),
                                        self._m(1, 1920, 0, 1.0, 1920, 1080)])
        self.assertEqual([(m["x"], m["y"]) for m in got], [(0, 0), (3840, 0)])
        self.assertFalse(any(m["exact"] for m in got))

    def test_mixed_scale_stacked(self):
        got = monitors.physical_layout([self._m(0, 0, 0, 2.0, 3840, 2160),
                                        self._m(1, 0, 1080, 1.0, 1920, 1080)])
        self.assertEqual([(m["x"], m["y"]) for m in got], [(0, 0), (0, 2160)])


class CollapseUniqueTest(unittest.TestCase):
    def test_keeps_only_unique_frames_and_returns_times(self):
        import os
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            src = d / "src.jpg"
            src.write_bytes(b"jpeg")
            names = [f"f_{i:04d}.jpg" for i in range(1, 6)]
            for n in names:
                os.link(src, d / n)          # 硬链接：5 个名字、同一份内容
            (d / "f_0002.jpg").unlink()
            (d / "f_0002.jpg").write_bytes(b"second")
            times = vs._collapse_unique(d, {"unique_at": [1, 2, 5]}, 4)
            left = sorted(p.name for p in d.iterdir())
            self.assertEqual(left, ["f_0001.jpg", "f_0002.jpg", "f_0003.jpg"])
            self.assertEqual(times, [0.0, 0.25, 1.0])
            self.assertEqual((d / "f_0002.jpg").read_bytes(), b"second")


class TextDigestTest(unittest.TestCase):
    def test_reports_what_appeared_and_vanished(self):
        frames = [{"file": "a", "text": "标题\n菜单\n确定"},
                  {"file": "b", "text": "标题\n菜单\n取消\n新提示"}]
        got = vs._text_digest(frames)
        self.assertEqual(got[0]["new"], ["标题", "菜单", "确定"])
        self.assertEqual(got[0]["gone"], [])
        self.assertEqual(got[1]["new"], ["取消", "新提示"])
        self.assertEqual(got[1]["gone"], ["确定"])

    def test_identical_frames_have_empty_digest(self):
        got = vs._text_digest([{"file": "a", "text": "x\ny"}, {"file": "b", "text": "x\ny"}])
        self.assertEqual((got[1]["new"], got[1]["gone"]), ([], []))


class DiffStatsTest(unittest.TestCase):
    def test_identical_images(self):
        a = bytes([7] * (640 * 360))
        frac, box = vs._diff_stats(a, a)
        self.assertEqual((frac, box), (0.0, None))

    def test_single_pixel_change_is_located(self):
        a = bytearray([7] * (640 * 360))
        b = bytearray(a)
        b[5 * 640 + 9] = 200          # y=5, x=9
        frac, box = vs._diff_stats(bytes(a), bytes(b))
        self.assertAlmostEqual(frac, 1 / (640 * 360))
        self.assertEqual(box, [9, 5, 9, 5])

    def test_block_bounding_box(self):
        a = bytearray([7] * (640 * 360))
        b = bytearray(a)
        for y in range(10, 14):
            for x in range(20, 30):
                b[y * 640 + x] = 250
        _, box = vs._diff_stats(bytes(a), bytes(b))
        self.assertEqual(box, [20, 10, 29, 13])

    def test_small_noise_under_tolerance_is_ignored(self):
        a = bytes([7] * (640 * 360))
        b = bytearray(a)
        b[0] = 12                    # 差 5 < tol
        frac, box = vs._diff_stats(a, bytes(b))
        self.assertEqual((frac, box), (0.0, None))


class MeanDiffTest(unittest.TestCase):
    def test_values(self):
        self.assertEqual(vs._mean_diff(b"\x00\x10", b"\x00\x10"), 0.0)
        self.assertAlmostEqual(vs._mean_diff(b"\x00\x10", b"\x02\x10"), 1.0)


class BackfillTimesTest(unittest.TestCase):
    def test_rewrites_cell_times_from_frame_times(self):
        with tempfile.TemporaryDirectory() as td:
            mf = Path(td) / "manifest.json"
            mf.write_text(json.dumps({"sheets": [{"cells": [
                {"t_frame": 1, "t_start": 0, "t_end": 1},
                {"t_frame": 3, "t_start": 2, "t_end": 3},
                {"t_frame": 99, "t_start": 8, "t_end": 9},
            ]}]}), encoding="utf-8")
            n = vs._backfill_times(mf, [0.0, 1.5, 4.2])
            self.assertEqual(n, 3)
            cells = json.loads(mf.read_text())["sheets"][0]["cells"]
            self.assertEqual((cells[0]["t_start"], cells[0]["t_end"]), (0.0, 1.5))
            self.assertEqual((cells[1]["t_start"], cells[1]["t_end"]), (1.5, 4.2))
            self.assertEqual((cells[2]["t_start"], cells[2]["t_end"]), (4.2, 5.2))

    def test_t_frame_is_a_time_not_an_index(self):
        # CLI 在 1fps 假设下给的 t_frame 是区间中点（秒）；当帧下标用会把时间码算错
        with tempfile.TemporaryDirectory() as td:
            mf = Path(td) / "manifest.json"
            mf.write_text(json.dumps({"sheets": [{"cells": [
                {"t_frame": 0.375, "t_start": 0, "t_end": 0.75},
                {"t_frame": 1.125, "t_start": 0.75, "t_end": 3},
                {"t_frame": 1.875, "t_start": 3, "t_end": 3.25},
            ]}]}), encoding="utf-8")
            n = vs._backfill_times(mf, [0.0, 3.0, 3.25])
            cells = json.loads(mf.read_text())["sheets"][0]["cells"]
            self.assertEqual(n, 3)
            self.assertEqual((cells[0]["t_start"], cells[0]["t_end"]), (0.0, 3.0))
            self.assertEqual(cells[2]["t_start"], 3.25)

    def test_no_times_is_a_noop(self):
        with tempfile.TemporaryDirectory() as td:
            mf = Path(td) / "manifest.json"
            mf.write_text('{"sheets": [{"cells": [{"t_frame": 1}]}]}')
            self.assertEqual(vs._backfill_times(mf, []), 0)


class PlatformCaptureTest(unittest.TestCase):
    """平台分派：命令拼得对不对（真的抓屏只在 Linux 上有环境）。"""

    def setUp(self):
        self._orig = (vs.IS_MAC, vs.IS_WIN, vs.IS_LINUX, vs._PLATFORM)
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        vs.IS_MAC, vs.IS_WIN, vs.IS_LINUX, vs._PLATFORM = self._orig
        self.tmp.cleanup()

    def _platform(self, name):
        vs.IS_MAC, vs.IS_WIN, vs.IS_LINUX = name == "mac", name == "win", name == "linux"
        vs._PLATFORM = name

    def _capture(self, path, **kw):
        calls = []

        def fake(cmd, *a, **k):
            calls.append(cmd)
            path.touch()
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with unittest.mock.patch.object(vs.subprocess, "run", fake):
            res = vs._capture_shot(path, **kw)
        return res, calls

    def test_mac_uses_screencapture(self):
        self._platform("mac")
        res, calls = self._capture(self.dir / "m.png")
        self.assertEqual(res, {})
        self.assertTrue(calls[0][0].endswith("screencapture"))
        self.assertIn("-x", calls[0])

    def test_mac_monitor_is_a_display_flag(self):
        self._platform("mac")
        _, calls = self._capture(self.dir / "m.png", monitor=1)
        cmd = calls[0]
        self.assertEqual(cmd[cmd.index("-D") + 1], "2")   # screencapture -D 从 1 开始

    def test_win_script_uses_copyfromscreen(self):
        self._platform("win")
        res, calls = self._capture(self.dir / "w.png")
        self.assertEqual(res, {})
        self.assertEqual(calls[0][0], "powershell")
        script = calls[0][-1]
        self.assertIn("CopyFromScreen", script)
        self.assertIn("VirtualScreen", script)

    def test_win_monitor_selects_screen(self):
        self._platform("win")
        _, calls = self._capture(self.dir / "w.png", monitor=0)
        self.assertIn("AllScreens[0]", calls[0][-1])

    def test_win_window_uses_foreground_window(self):
        self._platform("win")
        _, calls = self._capture(self.dir / "w.png", window=True)
        self.assertIn("GetForegroundWindow", calls[0][-1])

    def test_win_path_quote_is_escaped(self):
        ps = vs._win_capture_ps(Path("C:/a'b.png"), -1, False)
        self.assertIn("a''b.png", ps)

    @unittest.skipUnless(shutil.which("gnome-screenshot"), "gnome-screenshot 不在 PATH")
    def test_linux_uses_gnome_screenshot(self):
        self._platform("linux")
        _, calls = self._capture(self.dir / "l.png")
        self.assertTrue(calls[0][0].endswith("gnome-screenshot"))


class ImageHelpersTest(unittest.TestCase):
    """PIL 路径（跨平台默认）与 ImageMagick 口径一致：尺寸、裁剪、灰度。"""

    def setUp(self):
        try:
            from PIL import Image
        except Exception:  # noqa: BLE001
            self.skipTest("没有 Pillow")
        self.Image = Image
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "a.png"
        Image.new("RGB", (100, 50), (200, 30, 30)).save(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_size(self):
        self.assertEqual(vs._img_size(self.path), (100, 50))

    def test_crop_in_place(self):
        self.assertTrue(vs._img_crop(self.path, 10, 5, 20, 10))
        self.assertEqual(vs._img_size(self.path), (20, 10))

    def test_gray_is_w_h_bytes(self):
        gray = vs._img_gray(self.path, 16, 9)
        self.assertEqual(len(gray), 144)
        self.assertEqual(set(gray), {81})   # 纯色 → 全同一个灰度值（Rec601 luma）

    def test_fingerprint_and_small_gray(self):
        self.assertEqual(len(vs._fingerprint(self.path)), 144)
        self.assertEqual(len(vs._small_gray(self.path)), 640 * 360)


class BridgeAndPassthroughTest(unittest.TestCase):
    """原项目 7 个工具恢复的回归测试：蛇形→驼峰转换与 storyboard 新参数透传。

    宿主按 schema 过滤参数、CLI 按表收参数 —— 两处任何一处漏了都是静默失效，
    所以这里钉死"handler 里有的参数最终出现在桥/CLI 的入参里"。
    """

    def test_bridge_tool_converts_snake_to_camel(self):
        seen = {}

        def fake_bridge(cmd, args, timeout=600):
            seen["cmd"] = cmd
            seen["args"] = args
            return {"success": True, "text": "ok"}

        with unittest.mock.patch.object(vs, "_bridge", fake_bridge):
            out = vs._bridge_tool("zoom", {
                "input": "~/v.mp4", "cell_id": 3, "allow_anonymous": True,
                "out_dir": "/tmp/x", "transcript_file": "~/t.srt", "timeout": 5,
            })
        self.assertTrue(out["success"])
        a = seen["args"]
        self.assertEqual(a["cellId"], 3)
        self.assertTrue(a["allowAnonymous"])
        self.assertEqual(a["outDir"], "/tmp/x")
        self.assertTrue(a["transcriptFile"].endswith("t.srt"))
        self.assertNotIn("timeout", a)
        for snake in ("cell_id", "allow_anonymous", "out_dir", "transcript_file"):
            self.assertNotIn(snake, a)

    def test_storyboard_passes_restored_params(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            video = td / "v.mp4"
            video.write_bytes(b"fake")
            calls = []

            def fake_run(cmd, timeout):
                calls.append(cmd)
                manifest = Path(cmd[cmd.index("--manifest") + 1])
                manifest.write_text("{}", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with unittest.mock.patch.object(vs, "_run", fake_run):
                vs._storyboard({
                    "input": str(video), "out_dir": str(td / "out"),
                    "threshold": "60", "scan_gap": 2, "integral": False,
                    "tier_map": {"1": 3}, "burn": "none", "dry_run": True,
                    "cell_range": [2, 5], "quality": "high",
                    "cookies": "~/cookies.txt", "allow_anonymous": True,
                    "ocr": True, "hotwords": "鲸鲸 主人", "source_hash": True,
                })
            cmd = calls[0]
            self.assertEqual(cmd[cmd.index("--threshold") + 1], "60")
            self.assertEqual(cmd[cmd.index("--scan-gap") + 1], "2")
            self.assertEqual(cmd[cmd.index("--integral") + 1], "off")
            self.assertEqual(cmd[cmd.index("--tier-map") + 1], '{"1": 3}')
            self.assertIn("--dry-run", cmd)
            self.assertEqual(cmd[cmd.index("--cell-range") + 1], "2-5")
            self.assertEqual(cmd[cmd.index("--quality") + 1], "high")
            self.assertIn("--allow-anonymous", cmd)
            self.assertEqual(cmd[cmd.index("--ocr") + 1], "on")
            self.assertEqual(cmd[cmd.index("--hotwords") + 1], "鲸鲸 主人")
            self.assertIn("--source-hash", cmd)
            self.assertTrue(cmd[cmd.index("--cookies") + 1].endswith("cookies.txt"))


if __name__ == "__main__":
    unittest.main()
