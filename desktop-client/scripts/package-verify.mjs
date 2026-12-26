#!/usr/bin/env node
/**
 * 生产包内容校验（只存在于 scripts/，不进入生产 src 与 Windows 包）：
 * 确保打包源码与当前 src 一致、不包含测试入口或 E2E 环境变量，且 Windows exe 内
 * 含关键启动开关字符串。
 */

import fs from 'node:fs';
import path from 'node:path';

const REQUIRED_EXE_STRINGS = [
  'host-resolver-rules',
  'disable-quic',
  'unsafely-treat-insecure-origin-as-secure',
];
const REQUIRED_ASSET_FILES = ['icon-light.png', 'icon-dark.png'];
const PRODUCTION_SRC_FORBIDDEN_PATTERNS = [
  'AGENT_BRIDGE_CLIENT_E2E_SCRIPT',
  'AGENT_BRIDGE_CLIENT_E2E_OUTPUT',
  'AGENT_BRIDGE_CLIENT_E2E_NETLOG',
  'AGENT_BRIDGE_CLIENT_CONFIG',
  'AGENT_BRIDGE_CLIENT_USER_DATA',
  'AGENT_BRIDGE_CLIENT_TEST_MODE',
  'e2e-driver',
  'e2e-main',
];

export function walkFiles(rootDir) {
  const files = [];
  const walk = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (entry.isFile()) files.push(full);
    }
  };
  if (fs.existsSync(rootDir)) walk(rootDir);
  return files;
}

/**
 * 核对 Windows 生产包内容：仅含生产 src/package.json，不含测试入口或 E2E 环境变量通道；
 * 可选与当前源码逐字节比对；核对 Windows exe 内实际包含关键启动开关字符串。
 */
export function verifyProductionPackage(outputDir, options = {}) {
  const exeName = options.exeName || 'AgentBridgeClient.exe';
  const appDir = path.join(outputDir, 'resources', 'app');
  const packagedSrc = path.join(appDir, 'src');
  const errors = [];
  if (!fs.existsSync(appDir)) errors.push(`缺少 resources/app：${appDir}`);
  if (!fs.existsSync(packagedSrc)) errors.push(`缺少打包 src：${packagedSrc}`);
  if (fs.existsSync(path.join(appDir, 'test'))) errors.push('生产包不得包含 test/ 目录');
  if (fs.existsSync(path.join(appDir, 'scripts'))) errors.push('生产包不得包含 scripts/ 目录');
  const packageJsonPath = path.join(appDir, 'package.json');
  if (!fs.existsSync(packageJsonPath)) {
    errors.push('生产包缺少 resources/app/package.json');
  } else {
    try {
      const packagedMeta = JSON.parse(fs.readFileSync(packageJsonPath, 'utf8'));
      if (packagedMeta.scripts || packagedMeta.devDependencies) {
        errors.push('生产包 package.json 不得包含 scripts/devDependencies');
      }
      if (packagedMeta.main !== 'src/main.js') {
        errors.push(`生产包 package.json main 必须为 src/main.js（实际 ${packagedMeta.main}）`);
      }
    } catch (error) {
      errors.push(`生产包 package.json 解析失败：${error.message}`);
    }
  }

  const packagedFiles = fs.existsSync(packagedSrc) ? walkFiles(packagedSrc) : [];
  for (const file of packagedFiles) {
    const rel = path.relative(appDir, file);
    if (/(^|[\\/])(test|tests)([\\/]|$)/.test(rel) || /e2e/i.test(path.basename(file))) {
      errors.push(`生产包 src 中不得包含测试文件：${rel}`);
    }
    if (/\.(js|mjs|cjs)$/.test(file)) {
      const text = fs.readFileSync(file, 'utf8');
      for (const pattern of PRODUCTION_SRC_FORBIDDEN_PATTERNS) {
        if (text.includes(pattern)) errors.push(`生产源码 ${rel} 包含禁止的测试环境变量/入口：${pattern}`);
      }
    }
  }

  const packagedAssets = path.join(packagedSrc, 'assets');
  for (const assetName of REQUIRED_ASSET_FILES) {
    const assetPath = path.join(packagedAssets, assetName);
    if (!fs.existsSync(assetPath)) {
      errors.push(`生产包缺少应用图标资源：src/assets/${assetName}`);
      continue;
    }
    const header = fs.readFileSync(assetPath).subarray(0, 26);
    const signature = header.subarray(0, 8).toString('hex');
    const width = header.length >= 24 ? header.readUInt32BE(16) : 0;
    const height = header.length >= 24 ? header.readUInt32BE(20) : 0;
    const colorType = header.length >= 26 ? header[25] : -1;
    if (signature !== '89504e470d0a1a0a' || width !== 512 || height !== 512 || colorType !== 6) {
      errors.push(`应用图标资源无效（需 512x512 RGBA PNG）：src/assets/${assetName}`);
    }
  }

  if (options.sourceSrcDir) {
    const sourceFiles = walkFiles(options.sourceSrcDir);
    const relSet = new Set(packagedFiles.map((file) => path.relative(packagedSrc, file)));
    for (const sourceFile of sourceFiles) {
      const rel = path.relative(options.sourceSrcDir, sourceFile);
      if (!relSet.has(rel)) {
        errors.push(`生产包缺少源码文件：src/${rel}`);
        continue;
      }
      const packagedFile = path.join(packagedSrc, rel);
      if (!fs.existsSync(packagedFile)) continue;
      if (!fs.readFileSync(sourceFile).equals(fs.readFileSync(packagedFile))) {
        errors.push(`生产包源码与当前 src 不一致：src/${rel}`);
      }
    }
    for (const rel of relSet) {
      if (!fs.existsSync(path.join(options.sourceSrcDir, rel))) {
        errors.push(`生产包含有当前 src 不存在的文件：src/${rel}`);
      }
    }
  }

  const exePath = path.join(outputDir, exeName);
  let binaryChecked = false;
  if (options.checkExe !== false) {
    if (!fs.existsSync(exePath)) {
      errors.push(`缺少可执行文件：${exeName}`);
    } else {
      const binary = fs.readFileSync(exePath);
      binaryChecked = true;
      for (const required of REQUIRED_EXE_STRINGS) {
        if (!binary.includes(Buffer.from(required, 'latin1'))) {
          errors.push(`Windows exe 缺少关键开关字符串：${required}`);
        }
      }
    }
  }

  return {
    ok: errors.length === 0,
    errors,
    packagedFiles: packagedFiles.map((file) => path.relative(appDir, file)),
    binaryChecked,
    exePath,
  };
}

