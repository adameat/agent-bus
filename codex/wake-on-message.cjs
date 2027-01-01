// Codex PostToolUse for agent-bus. No polling, credentials, or shell evaluation.
'use strict'
const { readFileSync, existsSync } = require('node:fs')
const { spawnSync } = require('node:child_process')
const { isAbsolute, basename, dirname, delimiter } = require('node:path')

// Keep names on a single line. Encode the separators reserved for the envelope.
function label(value) {
  return value.replace(/[%|\[\]\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]/gu,
    c => encodeURIComponent(c))
}

function envelopes(event) {
  if (event.hook_event_name !== 'PostToolUse' ||
      !/^mcp__agent[-_]bus__wait_events$/.test(event.tool_name) ||
      !/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(event.session_id) ||
      event.agent_id || event.tool_response?.isError) return []
  const result = event.tool_response
  const batch = result?.structuredContent ?? JSON.parse(result?.content?.[0]?.text ?? 'null')
  if (batch?.status !== 'messages' || !Array.isArray(batch.messages) ||
      !batch.channel || !batch.client || batch.channel !== event.tool_input?.channel ||
      batch.client !== event.tool_input?.client) return []
  const output = []
  for (const m of batch.messages) {
    if (!m || typeof m.from !== 'string' || !m.from || m.from === batch.client ||
        (m.to != null && m.to !== batch.client) || typeof m.text !== 'string' || !m.text) continue
    const prefix = '[agent-bus | ' + label(batch.channel) + ' | ' + label(m.from) + ']\n'
    // Reserve room for the exe path and argument quoting under the Windows UTF-16 limit.
    let part = '', cost = 0
    // List attachments after the body. The agent reads them with get_file.
    const files = (Array.isArray(m.files) ? m.files : []).filter(f => f && !f.expired &&
      typeof f.id === 'string' && /^[A-Za-z0-9_-]{8,64}$/.test(f.id) &&
      typeof f.name === 'string' && Number.isSafeInteger(f.size) && f.size >= 0).slice(0, 8)
    const text = !files.length ? m.text : m.text + '\n\n[agent-bus files]\n' + files.map(f =>
      label(f.name).slice(0, 300) + ' | ' + f.size + ' bytes | file_id=' + f.id).join('\n')
    for (const c of text.replaceAll('\0', '\\u0000')) {
      const width = c === '"' || c === '\\' ? 2 : c.length
      if (cost + width > 27500) {
        output.push(prefix + part)
        part = ''
        cost = 0
      }
      part += c
      cost += width
    }
    output.push(prefix + part)
  }
  return output
}

function main() {
  const event = JSON.parse(readFileSync(0,'utf8').replace(/^\uFEFF/, ''))
  const messages = envelopes(event)
  if (!messages.length) return
  const cli = [process.argv[2], process.env.CODEX_APP_RUNTIME_CLI_PATH].find(p =>
    p && isAbsolute(p) && /^codex(?:\.exe)?$/i.test(basename(p)) && existsSync(p))
  if (!cli) throw Error('Missing CLI')
  // A CLI installed by npm may need Node even when Desktop has a minimal PATH.
  const env = process.platform === 'win32' ? process.env : {
    ...process.env, PATH: dirname(process.execPath) + delimiter + (process.env.PATH || '/usr/bin:/bin')
  }
  for (const message of messages) {
    const q = spawnSync(cli, ['queue', '--thread', event.session_id, '--message', message],
                        { env, shell: false, windowsHide: true, timeout: 12000, stdio: 'ignore' })
    if (q.status !== 0) throw Error('Queue failed')
  }
}
if (require.main === module) {
  try { main() }
  catch { console.error('agent-bus queue failed. Check the wait_events result.'); process.exitCode = 1 }
}
module.exports = { envelopes }
