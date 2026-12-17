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

test('dshbot is a first-class workspace agent with its own entry urls', () => {
  assert.deepEqual(WORKSPACE_AGENTS, ['dsh', 'pi', 'dshbot'])
  assert.equal(normalizeWorkspaceAgent('dshbot'), 'dshbot')
  assert.equal(normalizeWorkspaceAgent('unknown'), DEFAULT_WORKSPACE_AGENT)
  assert.equal(workspaceAgentLabel('dshbot'), 'DSH Bots')
  assert.equal(workspaceEntryUrl('dshbot', 'personal'), '/agent-workspace-dshbot/')
  assert.equal(workspaceEntryUrl('dshbot', 'shared'), '/agent-workspace-dshbot-shared/')
  assert.equal(workspaceTitle('dshbot', 'personal'), 'DSH Bots 工作台')
  assert.equal(workspaceTitle('dshbot', 'shared'), '小组共享 DSH Bots 工作台')
  assert.equal(workspaceAgentSupportsTerminal('dshbot'), false)
  assert.equal(workspaceAgentSupportsTerminal('dsh'), true)
  assert.equal(workspaceAgentSupportsTerminal('pi'), true)
})
