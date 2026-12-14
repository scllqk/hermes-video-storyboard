#!/usr/bin/env node
/**
 * bridge.mjs — Hermes 插件 → dsh-video-storyboard 核心库的桥。
 *
 * 原项目 8 个工具里，插件重做时只接了 video_storyboard（bin/storyboard.mjs），
 * video_zoom / video_probe / video_locate / video_help / video_index /
 * video_danmaku / video_subtitles 全丢了。这些工具的 execute 本来就几乎不依赖
 * DSH 宿主（只有"把图交成附件"那一步是宿主的），所以这里绕开宿主胶水层、
 * 直接调 src/storyboard/* 的核心函数，图片落盘返回路径，其余原样带回文本。
 *
 * 入参: stdin 一个 JSON 对象 { cmd, args }（args 键名与原工具契约一致，camelCase）。
 * 出参: stdout 最后一行 `@@RESULT@@` + JSON。库里可能有别的日志走 stdout，
 *       所以 Python 侧按标记取最后一行，不做整段 JSON 解析。
 * 环境: VIDEO_STORYBOARD_CLI_ROOT = CLI 仓库根目录（Python 侧注入）。
 */

import { readFileSync } from 'node:fs';
import { mkdir, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const ROOT = process.env.VIDEO_STORYBOARD_CLI_ROOT;
if (!ROOT) {
  process.stdout.write(`@@RESULT@@${JSON.stringify({ success: false, error: 'VIDEO_STORYBOARD_CLI_ROOT 未设置' })}\n`);
  process.exit(1);
}
const imp = (rel) => import(pathToFileURL(join(ROOT, rel)).href);

async function cmdHelp(args) {
  const { videoHelp } = await imp('src/storyboard/help.js');
  return { text: videoHelp(args.topic) };
}

async function cmdProbe(args) {
  const { probeVideo } = await imp('src/storyboard/probe.js');
  const { formatProbe, formatRemoteProbe } = await imp('src/storyboard/format.js');
  const { probeUrl } = await imp('src/storyboard/fetch.js');
  const { isHttpUrl } = await imp('src/storyboard/url.js');
  const fetchOptions = { cookies: args.cookies, allowAnonymous: args.allowAnonymous === true };
  if (isHttpUrl(args.input)) {
    const remote = await probeUrl(args.input, fetchOptions);
    return { text: formatRemoteProbe(remote) };
  }
  const info = { ...(await probeVideo(args.input)), path: args.input };
  const { duration, width, height, hasAudio, fps } = info;
  return { text: await formatProbe(info), probe: { duration, width, height, hasAudio, fps } };
}

async function cmdDanmaku(args) {
  const { fetchDanmaku, formatDanmaku, summarizeDanmaku } = await imp('src/storyboard/danmaku.js');
  const { validateDanmakuArgs } = await imp('src/storyboard/tool-spec.js');
  const problems = validateDanmakuArgs(args);
  if (problems.length > 0) throw new Error(`invalid arguments: ${problems.join('; ')}`);
  const got = await fetchDanmaku({ input: args.input, page: args.page ?? 1 });
  if (got.rows.length === 0) {
    return {
      text: `${got.bvid} 第 ${got.part.page} 集（cid ${got.part.cid}）没有弹幕`
        + `（接口返回 0 条）。这可能是新稿、或者 UP 主关了弹幕池 —— 不是工具出错。`,
      count: 0,
    };
  }
  const report = summarizeDanmaku(got.rows, {
    topShort: args.topShort ?? 20,
    minChars: args.minChars ?? 10,
    maxLong: args.maxLong ?? 60,
    filterAds: args.filterAds ?? true,
  });
  return { text: formatDanmaku(report, { stats: got.stats }), count: got.rows.length };
}

async function cmdIndex(args) {
  const { fetchSpriteIndex, formatIndex } = await imp('src/storyboard/sprite-index.js');
  const { validateIndexArgs } = await imp('src/storyboard/tool-spec.js');
  const problems = validateIndexArgs(args);
  if (problems.length > 0) throw new Error(`invalid arguments: ${problems.join('; ')}`);
  const outDir = args.outDir;
  await mkdir(outDir, { recursive: true });
  const idx = await fetchSpriteIndex({
    input: args.input,
    page: args.allParts ? 'all' : (args.page ?? 1),
    maxGapSec: args.maxGapSec ?? 10,
    log: () => {},
  });
  const images = [];
  for (const part of idx.parts) {
    for (let i = 0; i < part.sheets.length; i += 1) {
      const p = join(outDir, `index-${idx.bvid}-p${part.part.page}-${i + 1}.jpg`);
      await writeFile(p, part.sheets[i].data);
      images.push(p);
    }
  }
  return { text: formatIndex(idx), images, bvid: idx.bvid };
}

async function cmdLocate(args) {
  const { formatMatches, matchSegments, recallSegments } = await imp('src/storyboard/locate.js');
  const { resolveInput } = await imp('src/storyboard/fetch.js');
  const { runStoryboard } = await imp('src/storyboard/pipeline.js');
  if (!args?.input) throw new Error('input is required');
  if (!args?.query) throw new Error('query is required');
  const max = Math.min(20, Math.max(1, Number(args.max) || 5));
  const resolved = await resolveInput(args.input, {
    cookies: args.cookies, allowAnonymous: args.allowAnonymous === true,
  });
  let segments = recallSegments(resolved.path);
  if (!segments) {
    await runStoryboard({
      input: resolved.path, from: args.from, to: args.to, cells: 1,
      transcriptFile: args.transcriptFile, textOnly: true, encode: false,
    });
    segments = recallSegments(resolved.path);
  }
  if (!segments || segments.length === 0) {
    return {
      text: 'no transcript available for this file: run video_storyboard first, '
        + 'or pass transcript_file. Without a transcript there is nothing to match on.',
      matches: 0,
    };
  }
  const lo = Number.isFinite(args.from) ? args.from : 0;
  const hi = Number.isFinite(args.to) ? args.to : Infinity;
  const inWindow = segments.filter((x) => x.to >= lo && x.from <= hi);
  const matches = matchSegments(inWindow, args.query, { max });
  return { text: formatMatches(args.query, matches, { total: inWindow.length }), matches: matches.length };
}

async function cmdZoom(args) {
  const { boardOptions } = await imp('src/storyboard/board.js');
  const { lookupCell } = await imp('src/storyboard/cells.js');
  const { resolveInput } = await imp('src/storyboard/fetch.js');
  const { isHttpUrl } = await imp('src/storyboard/url.js');
  const { frameSourceFromDirect, resolveDirectUrl } = await imp('src/storyboard/direct-url.js');
  const { formatForDetail } = await imp('src/storyboard/format.js');
  const { validateZoomArgs } = await imp('src/storyboard/tool-spec.js');
  const problems = validateZoomArgs(args);
  if (problems.length > 0) throw new Error(`invalid arguments: ${problems.join('; ')}`);

  let from = args.from;
  let to = args.to;
  if (args.cellId !== undefined && args.cellId !== null) {
    const hit = await lookupCell(args.input, args.cellId);
    if (!hit) {
      throw new Error(`no cell map recorded for this input (cellId ${args.cellId}). `
        + 'Run video_storyboard on it first, or pass from/to.');
    }
    from = hit.from;
    to = hit.to;
  }
  const opts = boardOptions({ ...args, from, to }, { kind: 'zoom' });
  const fetchOptions = opts.fetchOptions;
  let frameSource = null;
  if (isHttpUrl(args.input)) {
    try {
      const resolved = await resolveInput(args.input, fetchOptions);
      frameSource = frameSourceFromDirect(
        resolved.frameSource
        ?? await resolveDirectUrl(args.input, { ...fetchOptions, height: fetchOptions.zoomHeight }),
      );
    } catch { /* 直链拿不到就退回本地低清 */ }
  }
  // 无宿主时 runWithHost 等价直调 runStoryboard（hostSpeechToText(null) = null，
  // ASR 走 asr.json 的 HTTP 端点，与 video_storyboard 同一条路）。
  const { runStoryboard } = await imp('src/storyboard/pipeline.js');
  const result = await runStoryboard({ ...opts, frameSource });
  const outDir = args.outDir;
  await mkdir(outDir, { recursive: true });
  const images = [];
  for (const sheet of result.sheets) {
    const p = join(outDir, `zoom-${sheet.sheet}.png`);
    await writeFile(p, sheet.png);
    images.push(p);
  }
  return {
    text: formatForDetail(result, { detail: args.detail ?? 'med' }),
    images,
    window: result.window ?? null,
  };
}

async function cmdSubtitles(args) {
  const { resolveInput } = await imp('src/storyboard/fetch.js');
  const { buildSubtitleStrip, DEFAULT_BAND } = await imp('src/storyboard/subtitle-strip.js');
  const { validateToolArgs } = await imp('src/storyboard/tool-spec.js');
  const problems = validateToolArgs(args);
  if (problems.length > 0) throw new Error(`invalid arguments: ${problems.join('; ')}`);
  const tc = (s) => {
    const m = Math.floor(s / 60);
    const r = Math.floor(s % 60);
    return `${m}:${String(r).padStart(2, '0')}`;
  };
  const outDir = args.outDir;
  await mkdir(outDir, { recursive: true });
  const out = join(outDir, 'subtitle-strip.jpg');
  const { path } = await resolveInput(args.input, {
    cookies: args.cookies,
    allowAnonymous: args.allowAnonymous === true,
  });
  const r = await buildSubtitleStrip({
    input: path,
    from: args.from ?? 0,
    ...(args.to !== undefined ? { to: args.to } : {}),
    maxStrips: args.maxStrips ?? 24,
    stepSec: args.stepSec ?? 3,
    band: Array.isArray(args.band) ? args.band : null,
    times: Array.isArray(args.times) ? args.times : null,
    out,
  });
  const bandText = r.bandSource === 'explicit'
    ? `explicit ${(r.band[0] * 100).toFixed(0)}%–${(r.band[1] * 100).toFixed(0)}%`
    : r.bandSource === 'detected'
      ? `detected ${(r.band[0] * 100).toFixed(0)}%–${(r.band[1] * 100).toFixed(0)}%`
      : `bottom ${(DEFAULT_BAND[0] * 100).toFixed(0)}%–${(DEFAULT_BAND[1] * 100).toFixed(0)}% `
        + '(fallback: no subtitle band detected — pass band:[y0,y1] if the subtitles sit higher)';
  const every = r.strips.length > 1 ? (r.strips[1].t - r.strips[0].t).toFixed(1) : '—';
  const text = [
    `subtitle strip: ${r.strips.length} strips, top to bottom, ~${every}s apart · `
      + `${tc(r.strips[0]?.t ?? 0)}–${tc(r.to)} · band = ${bandText}`,
    `timeline: ${r.strips.map((s) => tc(s.t)).join(' ')}`,
    'Read them in order: strip i (1-based) = the i-th time above. '
      + 'Blank strips mean no on-screen subtitle at that moment — that is information too, not a failure.',
  ].join('\n');
  return { text, images: [out] };
}

const COMMANDS = {
  help: cmdHelp,
  probe: cmdProbe,
  danmaku: cmdDanmaku,
  index: cmdIndex,
  locate: cmdLocate,
  zoom: cmdZoom,
  subtitles: cmdSubtitles,
};

async function main() {
  const raw = readFileSync(0, 'utf8');
  const { cmd, args } = JSON.parse(raw);
  const fn = COMMANDS[cmd];
  if (!fn) throw new Error(`unknown bridge cmd: ${cmd}`);
  const out = await fn(args ?? {});
  process.stdout.write(`@@RESULT@@${JSON.stringify({ success: true, ...out })}\n`);
}

main().catch((err) => {
  process.stdout.write(`@@RESULT@@${JSON.stringify({ success: false, error: String(err?.message ?? err) })}\n`);
  process.exitCode = 1;
});
