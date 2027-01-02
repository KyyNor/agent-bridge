import assert from 'node:assert/strict'
import test from 'node:test'
import {
  SETTINGS_MODULES,
  SETTINGS_RAIL_GROUPS,
  SETTINGS_SEARCH_ITEMS,
  searchSettingsItems,
  settingsModuleById,
  settingsModuleLocation,
  settingsSearchLocation,
} from '../src/lib/settingsCatalog.ts'

test('设置中心目录覆盖全部二级导航模块且分组不遗漏', () => {
  const ids = SETTINGS_MODULES.map(module => module.id)
  assert.deepEqual(ids, [
    'overview',
    'general',
    'models',
    'workspace',
    'knowledge',
    'memory',
    'schedules',
    'retention',
    'gateway',
    'users',
  ])
  const groupedIds = SETTINGS_RAIL_GROUPS.flatMap(group => group.ids)
  assert.deepEqual([...groupedIds].sort(), [...ids].sort())
  assert.equal(new Set(SETTINGS_MODULES.map(module => module.routeName)).size, ids.length)
  assert.equal(settingsModuleById('workspace').routeName, 'settings-workspace')
})

test('搜索索引引用合法模块，并支持中英文、字段名、多词与分区锚点', () => {
  for (const item of SETTINGS_SEARCH_ITEMS) {
    assert.ok(SETTINGS_MODULES.some(module => module.id === item.module), item.title)
  }
  assert.ok(searchSettingsItems('保留').some(item => item.module === 'retention'))
  assert.ok(searchSettingsItems('retention_detail_days').some(item => item.module === 'retention'))
  assert.ok(searchSettingsItems('Hindsight').some(item => item.module === 'memory' && item.anchor === 'memory-backend'))
  assert.ok(searchSettingsItems('mcp_timeout_seconds').some(item => item.module === 'gateway' && item.anchor === 'mcp-timeout'))
  assert.ok(searchSettingsItems('公共模型').some(item => item.module === 'models' && item.anchor === 'public-model'))
  for (const query of ['隔离客户端登录有效期', 'client_session_ttl_minutes', '直达链接']) {
    assert.ok(searchSettingsItems(query).some(item =>
      item.anchor === 'workspace-client-session' && item.module === 'workspace' && item.tab === 'runtime'))
  }
  assert.deepEqual(searchSettingsItems(''), [])
  assert.deepEqual(searchSettingsItems('不存在的配置项xyz'), [])
})

test('搜索与状态卡深链保留模块、Tab 与锚点', () => {
  const workspaceItem = SETTINGS_SEARCH_ITEMS.find(item => item.anchor === 'ai-vision')
  assert.ok(workspaceItem)
  assert.deepEqual(settingsSearchLocation(workspaceItem), {
    name: 'settings-workspace',
    query: { tab: 'ai-vision' },
    hash: '#ai-vision',
  })
  assert.deepEqual(settingsModuleLocation('retention', { anchor: 'retention' }), {
    name: 'settings-retention',
    hash: '#retention',
  })
  assert.deepEqual(settingsModuleLocation('overview'), { name: 'settings' })
  const groupsItem = SETTINGS_SEARCH_ITEMS.find(item => item.title === '维护小组')
  assert.ok(groupsItem)
  assert.deepEqual(settingsSearchLocation(groupsItem), {
    name: 'settings-users',
    query: { tab: 'groups' },
    hash: '#groups',
  })
})
