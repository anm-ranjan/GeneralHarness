// Pure helpers for Settings > MCP (components/Modals/McpSettings.jsx).
// A server spec is what /api/mcp/settings returns and takes; a form holds the
// same server as editable text (command line, KEY=value lines).

export const MASK = '********'

export const APPROVAL_LABELS = {
  ask: 'Ask before each call (like shell commands)',
  never: 'Never ask',
}

// The official draw.io MCP tool server (npm @drawio/mcp). DRAWIO_BROWSER=off
// returns the app.diagrams.net link instead of opening a browser on the backend machine.
export const PRESETS = {
  drawio: {
    name: 'drawio', enabled: true, command: 'npx', args: ['-y', '@drawio/mcp'],
    env: { DRAWIO_BROWSER: 'off' }, cwd: '', url: '', headers: {}, approval: 'ask', tools: [], timeout: 120,
  },
}

// Split a command line into words; "double" or 'single' quotes keep spaces.
export function splitCommandLine(text) {
  const words = []
  let current = ''
  let quote = ''
  let started = false
  for (const ch of String(text || '')) {
    if (quote) {
      if (ch === quote) quote = ''
      else current += ch
    } else if (ch === '"' || ch === "'") {
      quote = ch
      started = true
    } else if (/\s/.test(ch)) {
      if (started || current) words.push(current)
      current = ''
      started = false
    } else {
      current += ch
      started = true
    }
  }
  if (quote) return null
  if (started || current) words.push(current)
  return words
}

export function joinCommandLine(words) {
  return (words || []).map(w => (w === '' || /[\s"']/.test(w) ? `"${w.replace(/"/g, "'")}"` : w)).join(' ')
}

function mapToLines(map, sep) {
  return Object.entries(map || {}).map(([k, v]) => `${k}${sep}${v}`).join('\n')
}

function linesToMap(text, sep, what) {
  const out = {}
  for (const raw of String(text || '').split('\n')) {
    const line = raw.trim()
    if (!line || line.startsWith('#')) continue
    const at = line.indexOf(sep)
    if (at <= 0) return { error: `${what}: write each line as NAME${sep}value ("${line}").` }
    out[line.slice(0, at).trim()] = line.slice(at + sep.length).trim()
  }
  return { value: out }
}

export function serverForm(spec) {
  const s = spec || {}
  return {
    name: s.name || '',
    enabled: s.enabled !== false,
    kind: s.url ? 'url' : 'command',
    commandLine: s.command ? joinCommandLine([s.command, ...(s.args || [])]) : '',
    url: s.url || '',
    env: mapToLines(s.env, '='),
    headers: mapToLines(s.headers, ': '),
    cwd: s.cwd || '',
    approval: s.approval || 'ask',
    tools: (s.tools || []).join(', '),
    timeout: String(s.timeout || 120),
  }
}

export function emptyForm(existing = []) {
  let n = 1
  const names = new Set(existing.map(f => f.name))
  while (names.has(`server${n}`)) n += 1
  return { ...serverForm(null), name: `server${n}` }
}

// The spec to send for one form, or an error naming what to fix.
export function serverSpec(form) {
  const name = form.name.trim()
  if (!/^[A-Za-z0-9_-]{1,32}$/.test(name)) return { error: `Server name "${name}": use 1-32 letters, digits, - or _.` }
  const spec = {
    name, enabled: !!form.enabled, command: '', args: [], env: {}, cwd: form.cwd.trim(), url: '', headers: {},
    approval: form.approval in APPROVAL_LABELS ? form.approval : 'ask',
    tools: form.tools.split(/[\s,]+/).filter(Boolean),
    timeout: Number(form.timeout) || 120,
  }
  if (!Number.isInteger(spec.timeout) || spec.timeout < 5 || spec.timeout > 3600) {
    return { error: `${name}: the timeout must be 5 to 3600 seconds.` }
  }
  if (form.kind === 'url') {
    spec.url = form.url.trim()
    if (!/^https?:\/\/\S+$/.test(spec.url)) return { error: `${name}: enter an http:// or https:// address.` }
    const headers = linesToMap(form.headers, ':', `${name} headers`)
    if (headers.error) return headers
    spec.headers = headers.value
  } else {
    const words = splitCommandLine(form.commandLine)
    if (words === null) return { error: `${name}: a quote in the command line is not closed.` }
    if (!words.length) return { error: `${name}: enter the command that starts the server.` }
    spec.command = words[0]
    spec.args = words.slice(1)
  }
  const env = linesToMap(form.env, '=', `${name} environment`)
  if (env.error) return env
  spec.env = env.value
  return { spec }
}

export function settingsRequest(enabled, forms) {
  const servers = []
  const names = new Set()
  for (const form of forms) {
    const { spec, error } = serverSpec(form)
    if (error) return { error }
    if (names.has(spec.name)) return { error: `Server name "${spec.name}" is used twice.` }
    names.add(spec.name)
    servers.push(spec)
  }
  return { body: { enabled: !!enabled, servers } }
}

export function stateLabel(status, masterEnabled) {
  if (!masterEnabled) return { text: 'MCP is off', tone: 'faint' }
  const state = status?.state || 'stopped'
  if (state === 'ready') {
    const count = status.tools?.length || 0
    return { text: `Connected${status.server_info ? ` (${status.server_info})` : ''}, ${count} tool${count === 1 ? '' : 's'}`, tone: 'ok' }
  }
  if (state === 'starting') return { text: 'Starting… (the first npx run downloads the package)', tone: 'muted' }
  if (state === 'error') return { text: status.error || 'Failed to start', tone: 'danger' }
  if (state === 'off') return { text: 'Off', tone: 'faint' }
  return { text: 'Stopped', tone: 'faint' }
}

export function anyStarting(status) {
  return !!status?.enabled && (status.servers || []).some(s => s.status?.state === 'starting')
}
