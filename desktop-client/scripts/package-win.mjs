#!/usr/bin/env node
import { createRequire } from 'node:module';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { downloadArtifact } from '@electron/get';
import { extract } from '@electron-internal/extract-zip';
import { build, Platform } from 'electron-builder';
import { convertIcon } from 'app-builder-lib/out/util/iconConverter.js';
import { Data, NtExecutable, NtExecutableResource, Resource } from 'resedit';

import { verifyProductionPackage } from './package-verify.mjs';

const require = createRequire(import.meta.url);
const desktopRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const pkg = JSON.parse(fs.readFileSync(path.join(desktopRoot, 'package.json'), 'utf8'));
const { serverUrlFromToml, writePortableConfig } = require('./packaging.cjs');
const { DEFAULT_PLACEHOLDER_URL, validateServerUrl } = require('../src/config');

const ARTIFACT_NAME = 'AgentBridgeClient-win32-x64.exe';
const EXE_NAME = 'AgentBridgeClient.exe';

function readExecutableIcons(file) {
  const executable = NtExecutable.from(fs.readFileSync(file));
  const resources = NtExecutableResource.from(executable);
  return { executable, resources, groups: Resource.IconGroupEntry.fromEntries(resources.entries) };
}

function iconFrames(items) {
  return items.map((item) => {
    const data = Buffer.from(item.isRaw() ? item.bin : item.generate());
    return `${item.width || 256}x${item.height || 256}:${data.toString('base64')}`;
  }).sort().join('\n');
}

function verifyExecutableIcon(file, expected) {
  const { groups, resources } = readExecutableIcons(file);
  if (!groups.length || groups.some((group) => iconFrames(group.getIconItemsFromEntries(resources.entries)) !== expected)) {
    throw new Error(`EXE 图标资源与品牌源图标不一致：${file}`);
  }
}

async function prepareBrandIcon(staging, sourceSrcDir, exePath) {
  // prepackaged 输入会跳过 electron-builder 的应用 EXE 资源编辑。
  const { icons, isFallback } = await convertIcon({
    sources: [path.join(sourceSrcDir, 'assets', 'icon-light.png')],
    fallbackSources: [],
    roots: [sourceSrcDir],
    format: 'ico',
    outDir: path.join(staging, 'brand-icon'),
  });
  if (isFallback || icons.length !== 1) throw new Error('无法从亮色品牌图标生成 ICO');
  const iconPath = icons[0].file;
  const items = Data.IconFile.from(fs.readFileSync(iconPath)).icons.map(({ data }) => data);
  if (!items.length) throw new Error('亮色品牌 ICO 缺少图像');
  const { executable, resources, groups } = readExecutableIcons(exePath);
  if (!groups.length) throw new Error('Electron EXE 缺少可替换的图标组');
  for (const group of groups) {
    Resource.IconGroupEntry.replaceIconsForResource(resources.entries, group.id, group.lang, items);
  }
  resources.outputResource(executable);
  fs.writeFileSync(exePath, Buffer.from(executable.generate()));
  const expected = iconFrames(items);
  verifyExecutableIcon(exePath, expected);
  return { iconPath, expected };
}

function parseArgs(argv) {
  const result = { serverUrl: null, fromServerToml: undefined, outputDir: null, help: false };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--help' || arg === '-h') {
      result.help = true;
    } else if (arg === '--server-url') {
      const value = argv[i + 1];
      if (!value || value.startsWith('--')) throw new Error('--server-url 需要一个 URL 参数');
      result.serverUrl = value;
      i += 1;
    } else if (arg.startsWith('--server-url=')) {
      result.serverUrl = arg.slice('--server-url='.length);
    } else if (arg === '--from-server-toml') {
      const next = argv[i + 1];
      if (next && !next.startsWith('--')) {
        result.fromServerToml = next;
        i += 1;
      } else {
        result.fromServerToml = '';
      }
    } else if (arg.startsWith('--from-server-toml=')) {
      result.fromServerToml = arg.slice('--from-server-toml='.length);
    } else if (arg === '--output-dir') {
      const value = argv[i + 1];
      if (!value || value.startsWith('--')) throw new Error('--output-dir 需要一个目录参数');
      result.outputDir = value;
      i += 1;
    } else if (arg.startsWith('--output-dir=')) {
      result.outputDir = arg.slice('--output-dir='.length);
    } else {
      throw new Error(`未知参数：${arg}`);
    }
  }
  return result;
}

function printHelp() {
  console.log(`用法：npm run pack:win -- [选项]

选项：
  --server-url <http://IP:PORT>   指定打包进 config.json 的服务器地址
  --from-server-toml [路径]       从 server.toml 读取 host/port（默认 ../config/server.toml）
  --output-dir <目录>             输出目录（默认 release；新包请用独立目录，避免覆盖旧包）
  --help                          显示帮助

环境变量：
  AGENT_BRIDGE_SERVER_URL         未显式传参时使用的服务器地址
`);
}

function resolveServerUrl(cli, env) {
  if (cli.serverUrl !== null) {
    validateServerUrl(cli.serverUrl);
    return { serverUrl: cli.serverUrl.trim(), source: '--server-url', warning: '' };
  }
  if (cli.fromServerToml !== undefined) {
    const tomlPath = cli.fromServerToml
      ? path.resolve(process.cwd(), cli.fromServerToml)
      : path.resolve(desktopRoot, '..', 'config', 'server.toml');
    try {
      const text = fs.readFileSync(tomlPath, 'utf8');
      const parsed = serverUrlFromToml(text);
      if (parsed.placeholder) {
        return {
          serverUrl: DEFAULT_PLACEHOLDER_URL,
          source: `${tomlPath}（已回落占位符）`,
          warning: parsed.reason,
        };
      }
      return {
        serverUrl: parsed.serverUrl,
        source: tomlPath,
        warning: '',
      };
    } catch (error) {
      return {
        serverUrl: DEFAULT_PLACEHOLDER_URL,
        source: `${tomlPath}（读取失败，已回落占位符）`,
        warning: `读取 server.toml 失败：${error.message}`,
      };
    }
  }
  if (env.AGENT_BRIDGE_SERVER_URL) {
    validateServerUrl(env.AGENT_BRIDGE_SERVER_URL);
    return {
      serverUrl: env.AGENT_BRIDGE_SERVER_URL.trim(),
      source: 'AGENT_BRIDGE_SERVER_URL',
      warning: '',
    };
  }
  return { serverUrl: DEFAULT_PLACEHOLDER_URL, source: '默认占位符', warning: '' };
}

async function main() {
  const cli = parseArgs(process.argv.slice(2));
  if (cli.help) {
    printHelp();
    return;
  }
  const resolved = resolveServerUrl(cli, process.env);
  const electronVersion = String(pkg.devDependencies && pkg.devDependencies.electron || '').trim();
  if (!electronVersion) throw new Error('package.json 缺少 devDependencies.electron 版本');
  const releaseRoot = cli.outputDir
    ? path.resolve(process.cwd(), cli.outputDir)
    : path.join(desktopRoot, 'release');
  const artifactPath = path.join(releaseRoot, ARTIFACT_NAME);
  if (fs.existsSync(artifactPath)) {
    throw new Error(`目标文件已存在，请用 --output-dir 指定新目录：${artifactPath}`);
  }
  console.log(`[pack:win] Electron ${electronVersion}（win32-x64）`);
  console.log(`[pack:win] serverUrl 来源：${resolved.source}`);
  if (resolved.warning) console.warn(`[pack:win] 提示：${resolved.warning}`);
  console.log(`[pack:win] serverUrl：${resolved.serverUrl}`);

  console.log('[pack:win] 获取官方 Windows x64 Electron 压缩包…');
  const zipPath = await downloadArtifact({
    version: electronVersion,
    artifactName: 'electron',
    platform: 'win32',
    arch: 'x64',
    checksums: require('electron/checksums.json'),
  });
  console.log(`[pack:win] 使用压缩包：${zipPath}`);

  fs.mkdirSync(releaseRoot, { recursive: true });
  const staging = fs.mkdtempSync(path.join(releaseRoot, '.portable-build-'));
  try {
    const unpackedDir = path.join(staging, 'app');
    fs.mkdirSync(unpackedDir);
    await extract(zipPath, { dir: unpackedDir });
    fs.renameSync(path.join(unpackedDir, 'electron.exe'), path.join(unpackedDir, EXE_NAME));
    fs.rmSync(path.join(unpackedDir, 'resources', 'default_app.asar'), { force: true });

    const appDir = path.join(unpackedDir, 'resources', 'app');
    const sourceSrcDir = path.join(desktopRoot, 'src');
    const brand = await prepareBrandIcon(staging, sourceSrcDir, path.join(unpackedDir, EXE_NAME));
    fs.mkdirSync(appDir);
    const { name, version, description, main, author, license } = pkg;
    fs.writeFileSync(
      path.join(appDir, 'package.json'),
      JSON.stringify({ name, version, description, main, author, license }),
      'utf8',
    );
    fs.cpSync(sourceSrcDir, path.join(appDir, 'src'), { recursive: true });
    writePortableConfig(appDir, resolved.serverUrl);

    const verification = verifyProductionPackage(unpackedDir, { exeName: EXE_NAME, sourceSrcDir });
    if (!verification.ok) {
      throw new Error(`生产包内容校验失败：\n${verification.errors.join('\n')}`);
    }

    const outputDir = path.join(staging, 'output');
    await build({
      projectDir: desktopRoot,
      prepackaged: unpackedDir,
      targets: Platform.WINDOWS.createTarget('portable', 'x64'),
      publish: 'never',
      config: {
        appId: 'io.agentbridge.desktopclient',
        productName: 'AgentBridgeClient',
        electronVersion,
        directories: { output: outputDir },
        win: {
          icon: brand.iconPath,
          signAndEditExecutable: false,
        },
        // electron-builder 26.18 omits UNPACK_DIR_NAME for true, so each launch uses $PLUGINSDIR.
        portable: { artifactName: ARTIFACT_NAME, unpackDirName: true },
      },
    });

    const stagedArtifact = path.join(outputDir, ARTIFACT_NAME);
    verifyExecutableIcon(stagedArtifact, brand.expected);
    // 同一文件系统原子发布完整文件；目标名已被另一构建占用时拒绝覆盖。
    fs.linkSync(stagedArtifact, artifactPath);
    const sizeMiB = (fs.statSync(artifactPath).size / (1024 * 1024)).toFixed(1);
    console.log(`[pack:win] 完成：${artifactPath}（${sizeMiB} MiB）`);
  } finally {
    fs.rmSync(staging, { recursive: true, force: true });
  }
}

main().catch((error) => {
  console.error(`[pack:win] 失败：${error && error.message ? error.message : error}`);
  process.exitCode = 1;
});
