'use strict'
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { envelopes } = require('../codex/wake-on-message.cjs')
const { install } = require('../codex/install.cjs')

const event = {
  hook_event_name: 'PostToolUse',
  session_id: '00000000-1111-4222-8333-444444444444',
  tool_name: 'mcp__agent-bus__wait_events',
  tool_input: { channel: 'channel 1', client: 'codex' }
}
const msg = { from: 'второй', to: 'codex', text: 'привет!\n"тест" & $env:TEMP 🌐', seq: 1 }
const batch = { status: 'messages', ...event.tool_input, messages: [msg] }
const render = (changes = {}, overrides = {}) => envelopes({
  ...event, tool_response: { structuredContent: { ...batch, ...changes } }, ...overrides
})
const first = '[agent-bus | channel 1 | второй]\n' + msg.text

test('both MCP result formats and both spellings of the tool name', () => {
  assert.deepEqual(render(), [first])
  assert.deepEqual(render({}, {
    tool_name: 'mcp__agent_bus__wait_events',
    tool_response: { content: [{ type: 'text', text: JSON.stringify(batch) }] }
  }), [first])
})

test('preserves batch order and accepts broadcasts', () => {
  const broadcast = { ...msg, from: 'primary', to: null, text: 'next', seq: 2 }
  assert.deepEqual(render({ messages: [msg, broadcast] }),
    [first, '[agent-bus | channel 1 | primary]\nnext'])
})

test('only successful deliveries to this subscription wake the parent thread', () => {
  for (const status of ['superseded', 'timeout', 'left', 'cancelled', 'working']) {
    assert.deepEqual(render({ status }), [])
  }
  for (const fields of [{ to: 'other' }, { from: 'codex' }, { text: '' }]) {
    assert.deepEqual(render({ messages: [{ ...msg, ...fields }] }), [])
  }
  for (const b of [{ messages: [] }, { client: 'other' }, { channel: 'elsewhere' }]) {
    assert.deepEqual(render(b), [])
  }
  for (const e of [
    { agent_id: 'child' }, { session_id: 'invalid' }, { tool_name: 'mcp__other__wait_events' },
    { hook_event_name: 'PreToolUse' }, { tool_response: { isError: true, structuredContent: batch } }
  ]) assert.deepEqual(render({}, e), [])
})

test('encodes reserved characters in labels and preserves Unicode across splits', () => {
  const odd = { ...msg, from: 'a]\n|%' }
  assert.equal(render({ messages: [odd] })[0], '[agent-bus | channel 1 | a%5D%0A%7C%25]\n' + msg.text)
  const text = '😀"'.repeat(10000)
  const parts = render({ messages: [{ ...msg, text }] })
  assert.equal(parts.length, 2)
  assert.equal(parts.map(p => p.slice(p.indexOf('\n') + 1)).join(''), text)
})

test('lists attachments after the body and skips malformed or expired ones', () => {
  const files = [
    { id: 'AbCdEf123456_-xy', name: 'plan [v2]|final.md', size: 1234 },
    { id: 'short', name: 'bad-id.md', size: 1 },
    { id: 'ZZZZZZZZZZZZZZZZ', name: 'gone.md', size: 5, expired: true },
    { id: 'YYYYYYYYYYYYYYYY', name: 'no-size.md' }
  ]
  assert.deepEqual(render({ messages: [{ ...msg, files }] }), [
    first + '\n\n[agent-bus files]\nplan %5Bv2%5D%7Cfinal.md | 1234 bytes | file_id=AbCdEf123456_-xy'
  ])
  assert.deepEqual(render({ messages: [{ ...msg, files: [] }] }), [first])
  assert.deepEqual(render({ messages: [{ ...msg, files: 'nope' }] }), [first])
})

test('installer preserves unrelated hooks, quotes paths and can run twice', t => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'agent bus $test-'))
  t.after(() => fs.rmSync(home, { recursive: true, force: true }))
  const cli = path.join(home, 'codex.exe')
  const config = path.join(home, 'hooks.json')
  const other = { matcher: 'Bash', hooks: [{ type: 'command', command: 'echo test' }] }
  fs.writeFileSync(cli, '')
  fs.writeFileSync(config, JSON.stringify({ hooks: { PostToolUse: [other] } }))
  install(home, cli, 'win32')
  const saved = fs.readFileSync(config, 'utf8')
  const groups = JSON.parse(saved).hooks.PostToolUse
  assert.equal(groups.length, 2)
  assert.deepEqual(groups[0], other)
  assert.match(groups[1].hooks[0].command, /^& ".*" ".*\x60\$test-.*agent-bus-wake\.cjs" ".*codex\.exe"$/)
  assert.ok(fs.existsSync(path.join(home, 'hooks', 'agent-bus-wake.cjs')))
  install(home, cli, 'win32')
  assert.equal(fs.readFileSync(config, 'utf8'), saved)
  const conflict = JSON.stringify({ hooks: { PostToolUse: [groups[1], groups[1]] } })
  fs.writeFileSync(config, conflict)
  assert.throws(() => install(home, cli, 'win32'), /Conflicting/)
  assert.equal(fs.readFileSync(config, 'utf8'), conflict)
})

test('macOS hook uses absolute shell-quoted paths and passes messages as one argument', t => {
  const { execFileSync } = require('node:child_process')
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "agent's bus $test-"))
  t.after(() => fs.rmSync(home, { recursive: true, force: true }))
  const cli = path.join(home, 'Codex.app', 'Contents', 'Resources', 'codex')
  fs.mkdirSync(path.dirname(cli), { recursive: true })
  fs.writeFileSync(cli, '#!/bin/sh\nprintf "%s\\0" "$@" > "$OUTPUT"\n', { mode: 0o700 })
  install(home, cli, 'darwin')
  install(home, cli, 'darwin')
  const groups = JSON.parse(fs.readFileSync(path.join(home, 'hooks.json'))).hooks.PostToolUse
  assert.equal(groups.length, 1)
  const { command } = groups[0].hooks[0]
  assert.ok(command.startsWith("'" + process.execPath.replaceAll("'", "'\\''") + "' "))
  assert.ok(command.includes("agent'\\''s bus $test-"))
  if (process.platform === 'win32') return
  const output = path.join(home, 'arguments')
  const text = msg.text + "\n$(echo oops) ' | & \\"
  const structuredContent = { ...batch, messages: [{ ...msg, text }] }
  execFileSync('/bin/sh', ['-c', command], {
    input: JSON.stringify({ ...event, tool_response: { structuredContent } }),
    env: { OUTPUT: output, PATH: '/usr/bin:/bin' }
  })
  assert.deepEqual(fs.readFileSync(output, 'utf8').split('\0'), [
    'queue', '--thread', event.session_id, '--message', '[agent-bus | channel 1 | второй]\n' + text, ''
  ])
})

test('optional setup validates the config and refuses to replace another endpoint',
  { skip: !process.env.AGENTBUS_TEST_CLI }, t => {
    const { spawnSync } = require('node:child_process')
    const home = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-bus-config-'))
    t.after(() => fs.rmSync(home, { recursive: true, force: true }))
    const file = path.join(home, 'config.toml')
    fs.writeFileSync(file, '[features]\n# keep me\n[other]\ntest = true\n')
    const run = url => spawnSync(process.execPath, [
      path.resolve(__dirname, '../codex/install.cjs'), '--configure', process.env.AGENTBUS_TEST_CLI
    ], { env: { ...process.env, CODEX_HOME: home }, input: url + '\n', encoding: 'utf8', timeout: 30000 })
    const url = 'http://127.0.0.1:8765/private/mcp'
    const first = run(url)
    assert.equal(first.status, 0, first.stderr)
    assert.ok(!(first.stdout + first.stderr).includes(url))
    const result = fs.readFileSync(file, 'utf8')
    assert.ok(result.includes(url) && result.includes('test = true'))
    assert.match(result, /mcp_2026_07_28 = true/)
    assert.match(result, /tool_timeout_sec = 691200/)
    assert.equal(run(url).status, 0)
    assert.equal(run(url + '/other').status, 1)
    assert.equal(run('http://example.com/mcp').status, 1)
    assert.equal(fs.readFileSync(file, 'utf8'), result)
  })
