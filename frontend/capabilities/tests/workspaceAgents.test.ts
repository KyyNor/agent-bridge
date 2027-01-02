import assert from 'node:assert/strict'
import test from 'node:test'

import {
  DEFAULT_WORKSPACE_AGENT,
  WORKSPACE_AGENTS,
  normalizeWorkspaceAgent,
  workspaceAgentLabel,
  workspaceAgentSupportsTerminal,
  workspaceEntryUrl,
  workspaceTitle,
} from '../src/lib/workspaceAgents.ts'

test('dshbot and orca are first-class workspace agents with their own entry urls', () => {
  assert.deepEqual(WORKSPACE_AGENTS, ['dsh', 'pi', 'dshbot', 'orca', 'kettu'])
  assert.equal(normalizeWorkspaceAgent('dshbot'), 'dshbot')
  assert.equal(normalizeWorkspaceAgent('orca'), 'orca')
  assert.equal(normalizeWorkspaceAgent('kettu'), 'kettu')
  assert.equal(normalizeWorkspaceAgent('unknown'), DEFAULT_WORKSPACE_AGENT)
  assert.equal(workspaceAgentLabel('dshbot'), 'DSH Bots')
  assert.equal(workspaceAgentLabel('orca'), 'Orca')
  assert.equal(workspaceAgentLabel('kettu'), 'Kettu')
  assert.equal(workspaceEntryUrl('dshbot', 'personal'), '/agent-workspace-dshbot/')
  assert.equal(workspaceEntryUrl('dshbot', 'shared'), '/agent-workspace-dshbot-shared/')
  assert.equal(workspaceEntryUrl('orca', 'personal'), '/agent-workspace-orca/')
  assert.equal(workspaceEntryUrl('orca', 'shared'), '/agent-workspace-orca-shared/')
  assert.equal(workspaceEntryUrl('kettu', 'personal'), '/agent-workspace-kettu/')
  assert.equal(workspaceEntryUrl('kettu', 'shared'), '/agent-workspace-kettu-shared/')
  assert.equal(workspaceTitle('dshbot', 'personal'), 'DSH Bots 工作台')
  assert.equal(workspaceTitle('dshbot', 'shared'), '小组共享 DSH Bots 工作台')
  assert.equal(workspaceTitle('orca', 'personal'), 'Orca 工作台')
  assert.equal(workspaceTitle('orca', 'shared'), '小组共享 Orca 工作台')
  assert.equal(workspaceAgentSupportsTerminal('dshbot'), false)
  assert.equal(workspaceAgentSupportsTerminal('orca'), false)
  assert.equal(workspaceAgentSupportsTerminal('kettu'), false)
  assert.equal(workspaceAgentSupportsTerminal('dsh'), true)
  assert.equal(workspaceAgentSupportsTerminal('pi'), true)
})
