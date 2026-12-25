#!/usr/bin/env node
/**
 * 在当前 macOS 上交叉装配 Windows x64 绿色便携版：直接下载官方 Electron win32-x64 zip，
 * 解包后放入 resources/app 与可编辑的 config.json，全程不依赖 Wine / rcedit。
 */

import { createRequire } from 'node:module';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { downloadArtifact } from '@electron/get';
import extract from 'extract-zip';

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
const EXE_NAME = 'AgentBridgeClient.exe';

function parseArgs(argv) {
  const result = { serverUrl: null, fromServerToml: undefined, help: false };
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

async function main() {
  const cli = parseArgs(process.argv.slice(2));
  if (cli.help) {
    printHelp();
    return;
  }
  const resolved = resolveServerUrl(cli, process.env);
  const electronVersion = String(pkg.devDependencies && pkg.devDependencies.electron || '').trim();
  if (!electronVersion) throw new Error('package.json 缺少 devDependencies.electron 版本');
  const releaseRoot = path.join(desktopRoot, 'release');
  const outputDir = path.join(releaseRoot, APP_DIR_NAME);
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
  fs.copyFileSync(path.join(desktopRoot, 'package.json'), path.join(appDir, 'package.json'));
  fs.cpSync(path.join(desktopRoot, 'src'), path.join(appDir, 'src'), { recursive: true });

  const configResult = writePortableConfig(outputDir, resolved.serverUrl);
  const readmeResult = writePortableReadme(outputDir);
  const totalBytes = directorySize(outputDir);

  console.log('[pack:win] 完成');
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
