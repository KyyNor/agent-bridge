#!/usr/bin/env python3
"""用本机 DSH 的真实 profile 合成器、Pi 的实际设置解析器验证托管预算。

PYTHONPATH=src python scripts/verify-compaction.py --pi-root <pi-coding-agent 包目录>
加 --with-tui 在临时 DSH_HOME 安装受管插件并启动真实 TUI。全程不调用模型。
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import tempfile
import time

from agent_bridge.agent_workspace.compaction import compaction_reserve, effective_context_window
from agent_bridge.agent_workspace.models import workspace_model
from agent_bridge.agent_workspace.pi_injection import build_settings_payload
from agent_bridge.agent_workspace.terminal_adapter import TUI_PLUGIN_LIST
from agent_bridge.dsh.compaction import build_compaction_overlay
from agent_bridge.dsh.injection import MANAGED_API_KEY_ENV, build_model_overlay, dump_entry_list, load_entry_list
from agent_bridge.dsh.plugins import ensure_build_blocks, parse_plugin_list


DSH_PROBE = '''
import { renameSync, writeFileSync } from 'node:fs';
export const inject = ['agentDefaultModel', 'llm'];
export function apply(ctx, { resultPath, checkPresets }) {
  let busy = false;
  const check = setInterval(async () => {
    if (busy) return;
    busy = true;
    try {
      const defaultModel = ctx.get('agentDefaultModel').currentSelection();
      const llm = ctx.get('llm');
      const models = await Promise.all(['verify-text', 'verify-vision'].map(
        id => llm.resolveModelInfo('agent-bridge', id)));
      const registry = checkPresets ? ctx.get('agentPresets') : null;
      const ids = checkPresets ? ['standard', 'ptc', 'minimal', 'cordis', 'liangshen'] : [];
      const presets = await Promise.all(ids.map(id => registry.readDocument(id)));
      writeFileSync(resultPath + '.tmp', JSON.stringify({ defaultModel, models, presets }));
      renameSync(resultPath + '.tmp', resultPath);
      clearInterval(check);
    } catch { /* Wait for provider and presets to register. */ }
    finally { busy = false; }
  }, 150);
  ctx.effect(() => () => clearInterval(check));
}
'''


def compressors(entries):
    for row in entries:
        if row.get('disabled'):
            continue
        if row.get('name') == '@deepseek-ai/dsh-compaction-basic':
            yield row.get('config', {})
        config = row.get('config')
        if row.get('group') and isinstance(config, list):
            yield from compressors(config)
        if row.get('name') == '@deepseek-ai/dsh-agent-preset':
            yield from compressors(config.get('plugins', []))


MODELS = [
    workspace_model('verify-text', context_window=200_000, max_tokens=32_768, supports_vision=False),
    workspace_model('verify-vision', context_window=1_000_000, max_tokens=65_536, supports_vision=True),
    workspace_model('verify-small', context_window=8_000, max_tokens=2_048, supports_vision=False),
    workspace_model('verify-upstream'),
]


def verify_budget(config):
    policies = {p['model']: p for p in config['modelPolicies'] if p['provider'] == 'agent-bridge'}
    assert set(policies) == {model['id'] for model in MODELS if model['context_window']}
    for model in MODELS:
        window, output = effective_context_window(model['context_window']), model['max_tokens']
        if not window:
            continue
        policy = policies[model['id']]
        assert window - output - policy['headroomTokens'] == window - compaction_reserve(window)


def read_dsh_probe(command, *, env, root, result_path):
    import pty

    master, slave = pty.openpty()
    proc = None
    tail = b''
    try:
        try:
            proc = subprocess.Popen(command, env=env, cwd=root, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        finally:
            os.close(slave)
        deadline = time.monotonic() + 30
        while proc.poll() is None and time.monotonic() < deadline:
            if result_path.is_file():
                return json.loads(result_path.read_text())
            if select.select([master], [], [], 0.2)[0]:
                try:
                    tail = (tail + os.read(master, 65536))[-4000:]
                except OSError:
                    break
        # Web 横幅含临时登录 token，日志只汇报启动阶段，不输出进程原始内容。
        raise RuntimeError(f'DSH 运行探针未就绪：exit={proc.poll()}，已读取 {len(tail)} 字节启动输出')
    finally:
        if proc is not None and proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        os.close(master)


def verify_dsh_runtime(command, *, env, root, entries, check_presets=False, profile_args=()):
    probe = root / 'model-probe.mjs'
    probe.write_text(DSH_PROBE)
    result_path = root / 'model-probe.json'
    result_path.unlink(missing_ok=True)
    llm_config = next((entry.get('config') for entry in entries if entry.get('id') == 'llm-pi-ai'), None)
    patches = build_model_overlay(
        base_url='http://127.0.0.1:1/v1', models=MODELS, default_model='verify-vision', llm_config=llm_config,
    )
    patches += build_compaction_overlay(entries, models=MODELS)
    patches.append({'insert': [{
        'id': 'model-catalog-probe', 'name': str(probe),
        'config': {'resultPath': str(result_path), 'checkPresets': check_presets},
    }]})
    patch = root / 'verify-runtime.patch.yml'
    patch.write_text(dump_entry_list(patches))
    data = read_dsh_probe([*command, '--patch', str(patch), *profile_args], env=env, root=root, result_path=result_path)
    assert data['defaultModel'] == {'provider': 'agent-bridge', 'model': 'verify-vision'}
    for expected, model in zip(MODELS[:2], data['models'], strict=True):
        assert model['id'] == expected['id']
        assert model['context']['contextWindow'] == effective_context_window(expected['context_window'])
        assert model['defaultMaxTokens'] == expected['max_tokens']
        assert ('image' in model['inputModalities']) == expected['supports_vision']
    return data['presets']


def verify_dsh_tui(dsh, root, env):
    command = [dsh, '--profile', 'tui']
    subprocess.run([dsh, 'plugin', '--profile', 'tui', 'install'], env=env, check=True, timeout=120)
    ensure_build_blocks(root / 'profiles' / 'tui')
    for spec in parse_plugin_list(TUI_PLUGIN_LIST.read_text()):
        subprocess.run([dsh, 'plugin', '--profile', 'tui', 'add', spec], env=env, check=True, timeout=240)

    terminal_home = root / 'terminal-home'
    terminal_home.mkdir()
    env = {**env, 'HOME': str(terminal_home), 'DSH_TUI_BACKEND': 'dsh', 'TERM': 'xterm-256color'}
    user_patch = root / 'user-tui.patch.yml'
    user_patch.write_text(dump_entry_list([{'insert': [{
        'id': 'user-standard-compaction', 'name': '@deepseek-harness-tui/dsh-tui/preset-patch',
        'config': {'preset': 'standard', 'config': {'compaction-basic': {'auto': False}}},
    }]}]))
    command += ['--patch', str(user_patch)]
    dump = subprocess.check_output([*command, '--dump-config'], env=env, text=True, timeout=30)
    documents = verify_dsh_runtime(command, env=env, root=root, entries=load_entry_list(dump), check_presets=True)
    print('DSH TUI: default model, token limits and image modalities PASS', flush=True)
    for document in documents:
        entries = load_entry_list(document['content'])
        if document['agentPreset'] == 'liangshen':
            # TUI 通过 cordis-plugin-include 加载此 preset，覆盖项在 include 的 patches 中。
            configs = [override['config'] for row in entries for override in row['config'].get('patches', [])
                       if override['id'] == 'compaction-basic']
        else:
            configs = list(compressors(entries))
        assert configs, document['agentPreset']
        for config in configs:
            verify_budget(config)
            if document['agentPreset'] == 'standard':
                assert config['auto'] is False
        print(f'DSH tui/{document["agentPreset"]}: distinct model budgets PASS')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pi-root', type=Path, required=True)
    parser.add_argument('--with-tui', action='store_true', help='安装钉版 TUI 插件并检查运行期 preset')
    args = parser.parse_args()
    dsh = shutil.which('dsh')
    if not dsh:
        parser.error('需要本机 dsh')
    with tempfile.TemporaryDirectory(prefix='agent-bridge-compaction-') as directory:
        root = Path(directory)
        env = {**os.environ, 'DSH_HOME': str(root), MANAGED_API_KEY_ENV: 'local-probe-only', 'TERM': 'xterm-256color'}
        for name in ('sessions', 'storages', 'change-ledger', 'task-board'):
            (root / name).mkdir()
        for profile in ('web', 'acp'):
            def dump(patch=None):
                command = [dsh, '--profile', profile, '--dump-config']
                if patch:
                    command += ['--patch', str(patch)]
                result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)
                if result.returncode:
                    raise RuntimeError(f'DSH {profile} 配置合成失败，退出码 {result.returncode}')
                return load_entry_list(result.stdout)

            entries = dump()
            patches = build_compaction_overlay(entries, models=MODELS)
            patch = root / 'verify.patch.yml'
            patch.write_text(dump_entry_list(patches))
            effective = list(compressors(dump(patch)))
            assert effective
            for config in effective:
                verify_budget(config)
            print(f'DSH {profile}: active_compressors={len(effective)}, distinct model budgets PASS', flush=True)
            if profile == 'web':
                verify_dsh_runtime(
                    [dsh, '--profile', profile],
                    env=env, root=root, entries=entries,
                    profile_args=('--no-open', '--host', '127.0.0.1', '--port', '0'),
                )
                print('DSH Web: default model, token limits and image modalities PASS', flush=True)
        if args.with_tui:
            verify_dsh_tui(dsh, root, env)
        settings = build_settings_payload({}, default_model='verify-vision', models=MODELS)
        javascript = '''
import {SettingsManager} from SETTINGS;
import {shouldCompact} from COMPACTION;
const [payload, modelId, window, expected] = JSON.parse(process.argv[1]);
const settings = SettingsManager.inMemory(payload).getCompactionSettings({provider:'agent-bridge',id:modelId});
const boundary = window - settings.reserveTokens;
if (settings.reserveTokens !== expected || shouldCompact(boundary,window,settings) ||
    !shouldCompact(boundary+1,window,settings)) throw Error('错误的压缩边界');
console.log(`Pi: model=${modelId}, window=${window}, reserve=${settings.reserveTokens}, PASS`);
'''.replace('SETTINGS', json.dumps((args.pi_root / 'dist/core/settings-manager.js').resolve().as_uri())).replace('COMPACTION', json.dumps((args.pi_root / 'dist/core/compaction/compaction.js').resolve().as_uri()))
        for model in MODELS:
            window = effective_context_window(model['context_window'])
            if window:
                subprocess.run(['node', '--input-type=module', '-e', javascript,
                                json.dumps([settings, model['id'], window, compaction_reserve(window)])],
                               check=True, timeout=30)



if __name__ == '__main__':
    main()
