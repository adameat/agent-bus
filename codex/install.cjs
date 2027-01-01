// Install the Codex Desktop hook and optionally configure the MCP connection.
'use strict'
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { spawnSync } = require('node:child_process')
const { createInterface } = require('node:readline/promises')
const { Writable } = require('node:stream')

const matcher = '^mcp__agent[-_]bus__wait_events$'
const filename = 'agent-bus-wake.cjs'

function quote(value, platform) {
  if (platform !== 'win32') return "'" + value.replaceAll("'", "'\\''") + "'"
  // PowerShell expands $ and backticks even inside double quotes.
  return '"' + value.replace(/[$\x60"]/g, c => '\x60' + c) + '"'
}

function update(file, content) {
  if (fs.existsSync(file)) {
    if (fs.readFileSync(file, 'utf8') === content) return
    const backup = file + '.' + Date.now() + '.bak'
    fs.copyFileSync(file, backup, fs.constants.COPYFILE_EXCL)
    console.log('Backup:', backup)
  }
  const tmp = file + '.' + process.pid + '.tmp'
  fs.writeFileSync(tmp, content, { flag: 'wx', mode: 0o600 })
  fs.renameSync(tmp, file)
}

function install(home, cli, platform = process.platform, settings) {
  const name = platform === 'win32' ? 'codex.exe' : 'codex'
  if (!cli || !path.isAbsolute(cli) || path.basename(cli).toLowerCase() !== name ||
      !fs.statSync(cli).isFile()) throw Error('Pass the full path to ' + name)
  const script = path.join(home, 'hooks', filename)
  const config = path.join(home, 'hooks.json')
  const raw = fs.existsSync(config) ? fs.readFileSync(config, 'utf8').replace(/^\uFEFF/, '') : '{}'
  const doc = JSON.parse(raw)
  if (!doc || typeof doc !== 'object' || Array.isArray(doc) ||
      (doc.hooks != null && (typeof doc.hooks !== 'object' || Array.isArray(doc.hooks)))) {
    throw Error('Expected an object in hooks.json')
  }
  doc.hooks ??= {}
  const groups = doc.hooks.PostToolUse ??= []
  if (!Array.isArray(groups)) throw Error('Expected hooks.PostToolUse to be an array')

  const command = (platform === 'win32' ? '& ' : '') +
    [process.execPath, script, cli].map(p => quote(p, platform)).join(' ')
  const matches = groups.filter(g => g.matcher === matcher ||
    g.hooks?.some(h => h.command?.includes(filename)))
  if (!matches.length) {
    groups.push({ matcher, hooks: [{
      type: 'command', command, timeout: 30, statusMessage: 'Deliver agent-bus messages'
    }] })
  } else {
    const group = matches[0]
    if (matches.length !== 1 || group.matcher !== matcher || group.hooks?.length !== 1 ||
        group.hooks[0].type !== 'command' || !group.hooks[0].command?.includes(quote(script, platform))) {
      throw Error('Conflicting agent-bus hook. Review hooks.json before installing.')
    }
    group.hooks[0].command = command
  }

  const source = fs.readFileSync(path.join(__dirname, 'wake-on-message.cjs'), 'utf8')
  fs.mkdirSync(path.dirname(script), { recursive: true, mode: 0o700 })
  if (settings) update(path.join(home, 'config.toml'), settings)
  update(script, source)
  if (JSON.stringify(doc) !== JSON.stringify(JSON.parse(raw))) {
    update(config, JSON.stringify(doc, null, 2) + '\n')
  }
  console.log('Installed:', script)
  console.log('Review the command and trust it in Codex Settings > Hooks.')
}

function findCli(explicit) {
  const name = process.platform === 'win32' ? 'codex.exe' : 'codex'
  const candidates = explicit ? [explicit] : [
    process.env.CODEX_APP_RUNTIME_CLI_PATH,
    ...['/Applications', path.join(os.homedir(), 'Applications')].flatMap(dir =>
      ['Codex.app', 'ChatGPT.app'].map(app => path.join(dir, app, 'Contents/Resources', name))),
    ...(process.env.PATH || '').split(path.delimiter).filter(p => path.isAbsolute(p))
      .map(p => path.join(p, name))
  ]
  for (const cli of candidates) {
    if (!cli || !path.isAbsolute(cli) || path.basename(cli).toLowerCase() !== name ||
        !fs.existsSync(cli)) continue
    const q = spawnSync(cli, ['queue', '--help'], { encoding: 'utf8', timeout: 10000 })
    if (q.status === 0 && q.stdout.includes('--thread') && q.stdout.includes('--message')) return cli
  }
  throw Error('Pass the absolute path to a Codex CLI that supports queue --thread --message.')
}

async function readUrl() {
  const tty = !!process.stdin.isTTY
  const input = createInterface({
    input: process.stdin, terminal: tty,
    output: new Writable({ write(chunk, encoding, done) { done() } })
  })
  if (tty) process.stderr.write('MCP URL (hidden): ')
  try {
    const value = (await input.question('')).trim()
    const url = URL.canParse(value) && new URL(value)
    if (!url || url.username || url.password ||
        !(url.protocol === 'https:' || (url.protocol === 'http:' &&
          ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)))) {
      throw Error('Use an HTTPS endpoint or a loopback HTTP URL.')
    }
    return value
  } finally {
    input.close()
    if (tty) process.stderr.write('\n')
  }
}

// Let Codex edit and parse a private copy. Never pass the secret URL in argv.
function configure(home, cli, url) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-bus-'))
  try {
    const original = path.join(home, 'config.toml')
    const file = path.join(tmp, 'config.toml')
    if (fs.existsSync(original)) {
      if (fs.lstatSync(original).isSymbolicLink()) throw Error('Configure symlinked config.toml manually.')
      fs.writeFileSync(file, fs.readFileSync(original), { mode: 0o600 })
    }
    const run = (...args) => spawnSync(cli, args, {
      cwd: tmp, env: { ...process.env, CODEX_HOME: tmp }, encoding: 'utf8', timeout: 15000
    })
    if (run('features', 'enable', 'mcp_2026_07_28').status !== 0) {
      throw Error('Could not enable mcp_2026_07_28. Check your CLI version and config.toml.')
    }
    const get = () => run('mcp', 'get', 'agent-bus', '--json')
    let result = get()
    if (result.status !== 0) {
      fs.appendFileSync(file, '\n[mcp_servers.agent-bus]\nurl = ' + JSON.stringify(url) +
        '\ntool_timeout_sec = 691200\n')
      result = get()
    }
    let entry
    if (result.status === 0) {
      try { entry = JSON.parse(result.stdout) }
      catch { throw Error('Cannot read Codex MCP settings.') }
    }
    if (!entry?.enabled || entry.transport?.url !== url || entry.tool_timeout_sec !== 691200) {
      throw Error('Cannot add agent-bus safely. Review config.toml against codex/config.toml.example.')
    }
    return fs.readFileSync(file, 'utf8')
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true })
  }
}

async function main() {
  const args = process.argv.slice(2)
  const paths = args.filter(arg => arg !== '--configure')
  if (paths.length > 1) throw Error('Usage: node codex/install.cjs [--configure] [absolute-cli-path]')
  const cli = findCli(paths[0])
  const home = path.resolve(process.env.CODEX_HOME || path.join(os.homedir(), '.codex'))
  const settings = args.includes('--configure') ? configure(home, cli, await readUrl()) : undefined
  install(home, cli, process.platform, settings)
}

if (require.main === module) {
  main().catch(error => { console.error(error.message); process.exitCode = 1 })
}
module.exports = { install }
