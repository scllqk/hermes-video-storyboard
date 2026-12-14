import test from 'node:test';
import assert from 'node:assert/strict';
import { chmodSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';

import {
  describeMediaSearch, mediaCandidates, resolveMediaBinary,
} from '../src/storyboard/binaries.js';

function touch(path) {
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, 'not really an executable');
}

function fixture(t) {
  const root = mkdtempSync(join(tmpdir(), 'dsh-bin-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  return root;
}

test('binaries: 显式环境变量优先，即使文件不存在', () => {
  const path = join(tmpdir(), 'configured-ffmpeg');
  assert.equal(resolveMediaBinary('ffmpeg', {
    env: { DSH_FFMPEG_PATH: path }, platform: 'linux',
  }), path);
});

test('binaries: 先找 $DSH_HOME/tools/ffmpeg/bin，再找 $DSH_HOME/bin', (t) => {
  const home = fixture(t);
  const tools = join(home, 'tools', 'ffmpeg', 'bin', 'ffmpeg');
  const bin = join(home, 'bin', 'ffmpeg');
  touch(bin);
  touch(tools);

  const found = resolveMediaBinary('ffmpeg', {
    env: { DSH_HOME: home }, platform: 'linux',
  });
  assert.equal(found, tools);
  assert.ok(mediaCandidates('ffmpeg', {
    env: { DSH_HOME: home }, platform: 'linux',
  }).some((c) => c.path === bin));
});

test('binaries: 支持 DSH 安装根目录（$DSH_HOME 的上一级）', (t) => {
  const root = fixture(t);
  const home = join(root, '.dsh-home');
  const installRoot = join(root, 'app');
  const path = join(installRoot, 'tools', 'ffmpeg', 'bin', 'ffmpeg');
  touch(path);

  const found = resolveMediaBinary('ffmpeg', {
    env: { DSH_HOME: join(installRoot, '.dsh-home') }, platform: 'linux',
  });
  assert.equal(found, path);
});

test('binaries: Windows 使用 .exe 后缀', (t) => {
  const home = fixture(t);
  const path = join(home, 'bin', 'ffmpeg.exe');
  touch(path);

  assert.equal(resolveMediaBinary('ffmpeg', {
    env: { DSH_HOME: home }, platform: 'win32',
  }), path);
});

test('binaries: 找不到时回退裸命令，并在描述里列出搜索路径', (t) => {
  const home = fixture(t);
  assert.equal(resolveMediaBinary('ffprobe', {
    env: { DSH_HOME: home }, platform: 'linux',
  }), null);
  const text = describeMediaSearch('ffprobe', {
    env: { DSH_HOME: home }, platform: 'linux',
  });
  assert.match(text, /ffprobe not found; tried:/);
  assert.match(text, /tools\/ffmpeg\/bin/);
});

// issue #76：沙箱里 existsSync 会把 EACCES 吞成 false，报"not found"。
// 这两种情况必须能分开说，否则用户会一直重装 ffmpeg。
test('binaries: 读不到（EACCES）和不存在要分开报', (t) => {
  const home = fixture(t);
  const opts = {
    env: { DSH_HOME: home },
    platform: 'linux',
    probe: () => ({ ok: false, code: 'EACCES' }),
  };
  const text = describeMediaSearch('ffprobe', opts);
  assert.match(text, /cannot read it: EACCES/);
  assert.match(text, /sandbox/);
  assert.match(text, /DSH_FFPROBE_PATH/);
});

test('binaries: 全部 ENOENT 时不出现"读不到"的提示', (t) => {
  const home = fixture(t);
  const text = describeMediaSearch('ffprobe', {
    env: { DSH_HOME: home },
    platform: 'linux',
    probe: () => ({ ok: false, code: 'ENOENT' }),
  });
  assert.doesNotMatch(text, /cannot read/);
});

test('binaries: 会话工作区里的 tools/ffmpeg/bin 也在候选里', (t) => {
  const home = fixture(t);
  const workspace = join(home, 'ws');
  const path = join(workspace, 'tools', 'ffmpeg', 'bin', 'ffmpeg');
  touch(path);
  assert.equal(resolveMediaBinary('ffmpeg', {
    env: { DSH_HOME: home }, platform: 'linux', cwd: workspace,
  }), path);
});

test('binaries: DSH 目录都没有时从 PATH 解析出绝对路径（--ffmpeg-location 只认这个）', (t) => {
  const home = fixture(t);
  const binDir = join(home, 'sysbin');
  const path = join(binDir, 'ffmpeg');
  touch(path);
  chmodSync(path, 0o755);
  assert.equal(resolveMediaBinary('ffmpeg', {
    env: { DSH_HOME: home, PATH: binDir }, platform: 'linux',
  }), path);
});

test('binaries: PATH 段必须是绝对目录，相对段不作数', (t) => {
  const home = fixture(t);
  const binDir = join(home, 'sysbin');
  touch(join(binDir, 'ffmpeg'));
  chmodSync(join(binDir, 'ffmpeg'), 0o755);
  // 给相对段（以 cwd 为原点的 'sysbin'）——不得解析成相对路径
  assert.equal(resolveMediaBinary('ffmpeg', {
    env: { DSH_HOME: home, PATH: 'sysbin' }, platform: 'linux', cwd: home,
  }), null);
});

test('binaries: PATH 上的普通文件（不可执行）不算 ffmpeg', (t) => {
  const home = fixture(t);
  const binDir = join(home, 'sysbin');
  touch(join(binDir, 'ffmpeg')); // 不 chmod：0644
  assert.equal(resolveMediaBinary('ffmpeg', {
    env: { DSH_HOME: home, PATH: binDir }, platform: 'linux',
  }), null);
});

test('binaries: DSH 目录优先级高于 PATH', (t) => {
  const home = fixture(t);
  const dshPath = join(home, 'tools', 'ffmpeg', 'bin', 'ffmpeg');
  touch(dshPath);
  const binDir = join(home, 'sysbin');
  const pathPath = join(binDir, 'ffmpeg');
  touch(pathPath);
  chmodSync(pathPath, 0o755);
  assert.equal(resolveMediaBinary('ffmpeg', {
    env: { DSH_HOME: home, PATH: binDir }, platform: 'linux',
  }), dshPath);
});
