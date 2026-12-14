# hermes-video-storyboard

把视频变成「分镜宫格图 + 带时间码文本清单」的 Hermes 插件：模型看一眼图 + 清单，
就能回答「第几分钟发生了什么」「这句话在哪一格」，细节时再放大某一段。

本仓库 = **Hermes 插件本体**（根目录） + **内置的 dsh-video-storyboard CLI**
（`dsh-video-storyboard/` 子目录，含本机适配补丁）。

## 致谢与来源

- 底层视频处理 CLI（切镜检测、DP 打包排版、宫格渲染、转写/OCR 管线）来自
  **[@SAOS-3624/dsh-video-storyboard](https://github.com/SAOS-3624/dsh-video-storyboard)**
  （Apache-2.0，见 `dsh-video-storyboard/LICENSE`、`NOTICE`、`CREDITS.md`）。
  感谢上游作者与贡献者們的工作 — 本插件只是把它接进 Hermes 的工具层，
  没有重写任何核心算法。
- Hermes 插件桥（`__init__.py`、`bridge.mjs`、`scripts/`、`plugin.yaml`）为本仓库自研，
  作用是绕开原 DSH 宿主胶水层、直接调用 CLI 核心函数，并补上屏幕采集层。

## 本地补丁（`patches/local-cli.patch`）

相对上游 `main`（`a58b622`）的未提交改动，已一并打包进子目录并存为补丁文件，
方便对照上游：

| 文件 | 改动 |
|---|---|
| `bin/storyboard.mjs` | 新增 `--no-snap` / `--hotwords` / `--ocr on\|off` CLI 参数 |
| `src/storyboard/binaries.js` | ffmpeg/ffprobe 解析新增 PATH 回退（解析为绝对路径），修复系统安装时 yt-dlp 合流静默无声 |
| `src/storyboard/cli-options.js` | `--ocr on/off` 强制覆盖、热词透传 |
| `src/storyboard/url.js` | 例外放行 `198.18.0.0/15` fake-ip 池（Clash/mihomo TUN），字面量 SSRF 层仍拒内网 |
| `test/binaries.test.mjs`、`test/ytdlp-discovery.test.mjs` | 对应测试更新 |

## 安装

### 1. 插件本体

把本仓库拷到 Hermes 的插件目录并启用：

```bash
cp -r hermes-video-storyboard ~/.hermes/plugins/video-storyboard
# 或在 jingjing profile 下:
cp -r hermes-video-storyboard ~/.hermes/profiles/jingjing/plugins/video-storyboard
```

在对应 profile 的 `config.yaml` 中启用：

```yaml
plugins:
  enabled:
    - video-storyboard
```

### 2. CLI（本仓库已内置）

插件默认在插件目录同级找 CLI，可用环境变量覆盖：

```bash
export VIDEO_STORYBOARD_DIR=/path/to/hermes-video-storyboard/dsh-video-storyboard
```

> 发布前已把源码里的本机绝对路径（`/home/qk/...`）替换为相对/环境变量写法，
> `VIDEO_STORYBOARD_DIR` 未设置时回退为 `~/saos-3624/dsh-video-storyboard`，
> 请按你机器上的实际位置设置。

### 3. 运行时依赖

先跑自检：`node dsh-video-storyboard/bin/doctor.mjs`

- Node 18+
- `ffmpeg` / `ffprobe`（在 PATH 上即可，补丁已支持 PATH 解析）
- `yt-dlp`（链接取流；本地文件不需要）
- 可选：本地 ASR（SenseVoice 等）— 不配也能看图说话，只是答不出「讲了什么」
- 可选：屏幕采集 — Linux 的 `portal_grab.py` 需要系统 `python3-gi`（不要用 venv 的 python）；
  OCR 需要 `rapidocr_onnxruntime`（走系统 python）

## 工具一览

`video_storyboard`（主体）、`video_zoom`（放大某段）、`video_probe`（只读容器头）、
`video_locate`（台词 → 时间码）、`video_index` / `video_danmaku`（仅 B 站）、
`video_subtitles`（硬字幕裁剪）、`video_help`（按需取手册）、
`screen_storyboard`（屏幕/帧目录采集）、`video_storyboard_doctor`（环境自检）。

策略、档位、token 成本等细节看 `dsh-video-storyboard/docs/`（尤其 `入门-五分钟.zh.md`、`FAQ.zh.md`）。

## 许可

- CLI 子目录：Apache-2.0（上游），保留其 `LICENSE` / `NOTICE` / `CREDITS.md`。
- 插件本体（根目录新增代码）：MIT。

使用链接取流时请自行确认你对目标视频有相应授权，并遵守目标站点条款与当地法律。
本仓库不托管、不分发任何视频内容。
