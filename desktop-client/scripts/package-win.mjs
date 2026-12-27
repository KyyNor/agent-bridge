#!/usr/bin/env node
/**
 * 在当前 macOS 上交叉装配 Windows x64 绿色便携版：直接下载官方 Electron win32-x64 zip，
 * 解包后放入 resources/app 与可编辑的 config.json，全程不依赖 Wine / rcedit。
 */

import { createRequire } from 'node:module';
import fs from 'node:fs';
import path from 'node:path';
import { pipeline } from 'node:stream/promises';
import { fileURLToPath } from 'node:url';

import { downloadArtifact } from '@electron/get';
import { extract } from '@electron-internal/extract-zip';
import yazl from 'yazl';

import { verifyProductionPackage } from './package-verify.mjs';

const require = createRequire(import.meta.url);
const desktopRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const pkg = JSON.parse(fs.readFileSync(path.join(desktopRoot, 'package.json'), 'utf8'));
const {
  PLACEHOLDER_SERVER_URL,
  serverUrlFromToml,
  readTomlFile,
  writePortableConfig,
  writePortableReadme,
} = require(path.join(desktopRoot, 'src', 'packaging.js'));
const { validateServerUrl } = require(path.join(desktopRoot, 'src', 'config.js'));

const APP_DIR_NAME = 'AgentBridgeClient-win32-x64';
const ARCHIVE_NAME = `${APP_DIR_NAME}.zip`;
const EXE_NAME = 'AgentBridgeClient.exe';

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
  if (cli.serverUrl) {
    validateServerUrl(cli.serverUrl);
    return { serverUrl: cli.serverUrl.trim(), source: '--server-url', warning: '' };
  }
  if (cli.fromServerToml !== undefined) {
    const tomlPath = cli.fromServerToml
      ? path.resolve(process.cwd(), cli.fromServerToml)
      : path.resolve(desktopRoot, '..', 'config', 'server.toml');
    try {
      const text = readTomlFile(tomlPath);
      const parsed = serverUrlFromToml(text);
      if (parsed.placeholder) {
        return {
          serverUrl: PLACEHOLDER_SERVER_URL,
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
        serverUrl: PLACEHOLDER_SERVER_URL,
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
  return { serverUrl: PLACEHOLDER_SERVER_URL, source: '默认占位符', warning: '' };
}

function directorySize(dir) {
  let total = 0;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const target = path.join(dir, entry.name);
    if (entry.isDirectory()) total += directorySize(target);
    else if (entry.isFile()) total += fs.statSync(target).size;
  }
  return total;
}

function formatBytes(bytes) {
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
}

async function writePortableArchive(outputDir, archivePath) {
  const staging = fs.mkdtempSync(path.join(path.dirname(archivePath), '.portable-zip-'));
  const stagedArchive = path.join(staging, ARCHIVE_NAME);
  try {
    const archive = new yazl.ZipFile();
    const entries = fs.readdirSync(outputDir, { recursive: true, withFileTypes: true });
    for (const entry of entries) {
      if (!entry.isFile()) continue;
      const file = path.join(entry.parentPath, entry.name);
      const member = path.relative(outputDir, file).split(path.sep).join('/');
      archive.addFile(file, `${APP_DIR_NAME}/${member}`);
    }
    const output = pipeline(archive.outputStream, fs.createWriteStream(stagedArchive));
    archive.on('error', (error) => archive.outputStream.destroy(error));
    archive.end();
    await output;
    fs.renameSync(stagedArchive, archivePath);
  } finally {
    fs.rmSync(staging, { recursive: true, force: true });
  }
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
  const outputDir = path.join(releaseRoot, APP_DIR_NAME);
  const archivePath = path.join(releaseRoot, ARCHIVE_NAME);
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
  });
  console.log(`[pack:win] 使用压缩包：${zipPath}`);

  fs.mkdirSync(releaseRoot, { recursive: true });
  fs.rmSync(outputDir, { recursive: true, force: true });
  fs.mkdirSync(outputDir, { recursive: true });
  await extract(zipPath, { dir: path.resolve(outputDir) });

  const oldExe = path.join(outputDir, 'electron.exe');
  const newExe = path.join(outputDir, EXE_NAME);
  if (fs.existsSync(oldExe)) fs.renameSync(oldExe, newExe);

  const defaultAppAsar = path.join(outputDir, 'resources', 'default_app.asar');
  if (fs.existsSync(defaultAppAsar)) fs.rmSync(defaultAppAsar, { force: true });

  const appDir = path.join(outputDir, 'resources', 'app');
  fs.mkdirSync(appDir, { recursive: true });
  // 生产 package.json 仅保留运行所需字段，不携带 scripts/devDependencies 中的测试入口。
  const productionPackage = {
    name: pkg.name,
    version: pkg.version,
    private: true,
    description: pkg.description,
    main: pkg.main,
    author: pkg.author,
    license: pkg.license,
    engines: pkg.engines,
  };
  fs.writeFileSync(
    path.join(appDir, 'package.json'),
    `${JSON.stringify(productionPackage, null, 2)}\n`,
    'utf8',
  );
  fs.cpSync(path.join(desktopRoot, 'src'), path.join(appDir, 'src'), { recursive: true });

  const configResult = writePortableConfig(outputDir, resolved.serverUrl);
  const readmeResult = writePortableReadme(outputDir);

  const verification = verifyProductionPackage(outputDir, {
    exeName: EXE_NAME,
    sourceSrcDir: path.join(desktopRoot, 'src'),
  });
  if (!verification.ok) {
    throw new Error(
      `生产包内容校验失败：\n${verification.errors.map((item) => `  - ${item}`).join('\n')}`,
    );
  }
  const totalBytes = directorySize(outputDir);

  console.log('[pack:win] 生产包内容校验通过（源码一致、无测试入口、关键开关字符串存在）');
  await writePortableArchive(outputDir, archivePath);
  console.log('[pack:win] 完成');
  console.log(`  下载归档：${archivePath}（${formatBytes(fs.statSync(archivePath).size)}）`);
  console.log(`  输出目录：${outputDir}`);
  console.log(`  可执行文件：${newExe}`);
  console.log(`  配置文件：${configResult.path}`);
  console.log(`  使用说明：${readmeResult.path}`);
  console.log(`  目录体积：${formatBytes(totalBytes)}（${totalBytes} 字节）`);
}

main().catch((error) => {
  console.error(`[pack:win] 失败：${error && error.message ? error.message : error}`);
  process.exitCode = 1;
});
