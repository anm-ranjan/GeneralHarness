import test from 'node:test'
import assert from 'node:assert/strict'
import {
  MASK, PRESETS, emptyForm, joinCommandLine, serverForm, serverSpec, settingsRequest, splitCommandLine, stateLabel,
} from './mcpSettings.js'

test('command lines split on spaces and keep quoted words', () => {
  assert.deepEqual(splitCommandLine('npx -y @drawio/mcp'), ['npx', '-y', '@drawio/mcp'])
  assert.deepEqual(splitCommandLine('"C:\\Program Files\\node\\npx.cmd" -y "a b" \'\''), ['C:\\Program Files\\node\\npx.cmd', '-y', 'a b', ''])
  assert.equal(splitCommandLine('npx "open'), null)
  assert.equal(joinCommandLine(['C:\\Program Files\\x.exe', '-y', 'a']), '"C:\\Program Files\\x.exe" -y a')
})

test('a spec survives a round trip through the form', () => {
  const { spec } = serverSpec(serverForm(PRESETS.drawio))
  assert.deepEqual(spec, PRESETS.drawio)
  const remote = { ...PRESETS.drawio, name: 'r', command: '', args: [], env: {}, url: 'http://h:3001/mcp', headers: { Authorization: MASK } }
  assert.deepEqual(serverSpec(serverForm(remote)).spec, remote)
})

test('validation names the server and the problem', () => {
  assert.match(serverSpec({ ...serverForm(PRESETS.drawio), name: 'bad name' }).error, /letters, digits/)
  assert.match(serverSpec({ ...serverForm(PRESETS.drawio), commandLine: '' }).error, /command/)
  assert.match(serverSpec({ ...serverForm(PRESETS.drawio), env: 'NOEQUALS' }).error, /NAME=value/)
  assert.match(serverSpec({ ...serverForm(PRESETS.drawio), kind: 'url', url: 'ftp://x' }).error, /http/)
  assert.match(serverSpec({ ...serverForm(PRESETS.drawio), timeout: '2' }).error, /timeout/)
  const forms = [serverForm(PRESETS.drawio), serverForm(PRESETS.drawio)]
  assert.match(settingsRequest(true, forms).error, /used twice/)
  assert.deepEqual(settingsRequest(false, []).body, { enabled: false, servers: [] })
})

test('new servers get a free name; state labels', () => {
  assert.equal(emptyForm([{ name: 'server1' }]).name, 'server2')
  assert.equal(stateLabel({ state: 'ready', tools: [1, 2], server_info: 'drawio-mcp 1.13.1' }, true).text, 'Connected (drawio-mcp 1.13.1), 2 tools')
  assert.equal(stateLabel({ state: 'error', error: 'Program not found' }, true).tone, 'danger')
  assert.equal(stateLabel({ state: 'ready' }, false).text, 'MCP is off')
})
