import { useEffect, useState } from 'react'
import { api, isAbandonedRequest } from '../../api'
import { useApp } from '../../context/AppContext'
import {
  APPROVAL_LABELS, PRESETS, anyStarting, emptyForm, serverForm, settingsRequest, stateLabel,
} from '../../mcpSettings'

const fieldClass = 'bg-surface border border-line rounded px-3 py-1.5 font-mono text-[12.5px] text-text-default placeholder:text-faint outline-none focus:border-line-hover'
const inputClass = `w-full ${fieldClass}`
const selectClass = 'bg-surface border border-line rounded px-3 py-1.5 text-[12.5px] text-text-default outline-none focus:border-line-hover'
const primaryButton = 'px-3 py-1 text-[12px] font-medium text-accent border border-accent/30 rounded hover:bg-accent-soft transition-colors disabled:opacity-40'
const button = 'px-3 py-1 text-[12px] text-muted border border-line rounded hover:text-text-bright hover:border-line-hover transition-colors disabled:opacity-40'
const TONES = { ok: 'text-ok', danger: 'text-danger', muted: 'text-muted', faint: 'text-faint' }
const POLL_MS = 2000

// Settings > MCP: MCP servers whose tools the Native agent may use. Saved on
// this host (data/mcp_settings.json, replacing agent_config.yaml's mcp:) and
// applied at once: servers start in the background.
export default function McpSettings() {
  const { dispatch } = useApp()
  const [status, setStatus] = useState(null)
  const [enabled, setEnabled] = useState(false)
  const [forms, setForms] = useState([])
  const [dirty, setDirty] = useState(false)
  const [busy, setBusy] = useState('')
  const [msg, setMsg] = useState(null)

  function load(next, keepForms = false) {
    setStatus(next)
    if (!keepForms) {
      setEnabled(!!next.enabled)
      setForms((next.servers || []).map(serverForm))
      setDirty(false)
    }
  }

  useEffect(() => {
    api('GET', '/api/mcp/settings').then(next => load(next)).catch(err => {
      if (!isAbandonedRequest(err)) setMsg({ error: err.detail || err.message })
    })
  }, [])

  // While a server is starting, refresh its state (forms are left as edited).
  useEffect(() => {
    if (!anyStarting(status)) return undefined
    const timer = setTimeout(() => {
      api('GET', '/api/mcp/settings').then(next => {
        load(next, true)
        if (!anyStarting(next)) api('GET', '/api/health').then(data => dispatch({ type: 'SET_HEALTH', payload: data })).catch(() => {})
      }).catch(() => {})
    }, POLL_MS)
    return () => clearTimeout(timer)
  }, [status])

  async function run(part, method, path, body, done) {
    setBusy(part)
    setMsg(null)
    try {
      load(await api(method, path, body), part === 'restart' && dirty)
      setMsg({ ok: done })
    } catch (err) {
      if (!isAbandonedRequest(err)) setMsg({ error: err.detail || err.message })
    } finally {
      setBusy('')
    }
  }

  function save(e) {
    e.preventDefault()
    const { body, error } = settingsRequest(enabled, forms)
    if (error) { setMsg({ error }); return }
    run('save', 'PUT', '/api/mcp/settings', body, body.enabled
      ? 'Saved. Servers are starting; their tools are offered from the next request once connected.'
      : 'Saved. MCP is off.')
  }

  const touched = () => { setDirty(true); setMsg(null) }
  const edit = (index, patch) => { setForms(prev => prev.map((f, i) => (i === index ? { ...f, ...patch } : f))); touched() }
  const add = form => { setForms(prev => [...prev, form]); touched() }
  const remove = index => { setForms(prev => prev.filter((_, i) => i !== index)); touched() }

  if (!status) return msg?.error ? <p className="text-[12px] text-danger" role="alert">{msg.error}</p> : null
  const statusByName = Object.fromEntries((status.servers || []).map(s => [s.name, s.status]))
  const hasDrawio = forms.some(f => f.name === 'drawio')

  return (
    <form onSubmit={save} className="space-y-4">
      <div>
        <h4 className="text-[13px] font-bold text-text-bright">MCP servers</h4>
        <p className="text-[12px] text-muted leading-snug">
          Tools from Model Context Protocol servers (for example draw.io diagrams) for Native threads, named
          {' '}<code className="font-mono">mcp__server__tool</code>. Servers run on this host; a command such as
          {' '}<code className="font-mono">npx</code> needs Node.js. Codex, Claude and Antigravity threads use their own MCP setup.
          Now using {status.source === 'settings' ? 'the servers set here' : 'agent_config.yaml'}.
        </p>
        {!status.package_ok && <p className="text-[12px] text-danger mt-1">{status.package_error}</p>}
        {status.error && <p className="text-[12px] text-danger mt-1">{status.error}</p>}
      </div>

      <label className="flex items-center gap-2 text-[12.5px] text-text-default">
        <input type="checkbox" checked={enabled} onChange={e => { setEnabled(e.target.checked); touched() }} />
        Use MCP servers <span className="text-[11px] text-faint">(config: {status.config.enabled ? 'on' : 'off'})</span>
      </label>

      {forms.length === 0 && <p className="text-[12px] text-faint">No servers yet.</p>}
      {forms.map((form, index) => (
        <ServerCard
          key={index}
          form={form}
          status={dirty ? null : statusByName[form.name]}
          masterEnabled={status.enabled}
          busy={busy}
          onEdit={patch => edit(index, patch)}
          onRemove={() => remove(index)}
          onRestart={() => run('restart', 'POST', `/api/mcp/servers/${encodeURIComponent(form.name)}/restart`, undefined, `Restarting ${form.name}…`)}
        />
      ))}

      <div className="flex flex-wrap items-center gap-2">
        <button type="button" className={button} disabled={!!busy} onClick={() => add(emptyForm(forms))}>Add server</button>
        {!hasDrawio && (
          <button type="button" className={button} disabled={!!busy} onClick={() => add(serverForm(PRESETS.drawio))}
            title="npx -y @drawio/mcp: diagrams as app.diagrams.net links">
            Add draw.io
          </button>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-2 border-t border-line pt-3">
        <button type="submit" disabled={!!busy} className={primaryButton}>{busy === 'save' ? 'Saving…' : 'Save and apply'}</button>
        {status.source === 'settings' && (
          <button type="button" disabled={!!busy} className={button}
            onClick={() => run('reset', 'DELETE', '/api/mcp/settings', undefined, 'Back to agent_config.yaml.')}>
            Use config default
          </button>
        )}
        {dirty && <span className="text-[11.5px] text-warn">Unsaved changes</span>}
        <span className="text-[11.5px] text-faint">Config: {status.config.servers.join(', ') || 'no servers'}</span>
      </div>
      {msg && (msg.error
        ? <p className="text-[12px] text-danger whitespace-pre-wrap" role="alert">{msg.error}</p>
        : <p className="text-[12px] text-ok whitespace-pre-wrap" role="status">{msg.ok}</p>)}
    </form>
  )
}

function ServerCard({ form, status, masterEnabled, busy, onEdit, onRemove, onRestart }) {
  const label = status ? stateLabel(status, masterEnabled) : { text: 'Save to apply', tone: 'faint' }
  return (
    <div className="border border-line rounded-md p-3 space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        <input value={form.name} onChange={e => onEdit({ name: e.target.value })} spellCheck={false}
          className={`${fieldClass} w-40`} aria-label="Server name" />
        <label className="flex items-center gap-1.5 text-[12px] text-text-default">
          <input type="checkbox" checked={form.enabled} onChange={e => onEdit({ enabled: e.target.checked })} /> On
        </label>
        <select value={form.kind} onChange={e => onEdit({ kind: e.target.value })} className={selectClass} aria-label="Transport">
          <option value="command">Program (stdio)</option>
          <option value="url">HTTP address</option>
        </select>
        <span className="ml-auto flex items-center gap-2">
          {status?.state && status.state !== 'off' && masterEnabled && (
            <button type="button" className={button} disabled={!!busy} onClick={onRestart}>Restart</button>
          )}
          <button type="button" className="px-3 py-1 text-[12px] text-muted border border-line rounded hover:text-danger hover:border-danger/40 transition-colors disabled:opacity-40" disabled={!!busy} onClick={onRemove}>Remove</button>
        </span>
      </div>
      {form.kind === 'url' ? (
        <>
          <input value={form.url} onChange={e => onEdit({ url: e.target.value })} spellCheck={false}
            placeholder="http://127.0.0.1:3001/mcp" className={inputClass} aria-label="Server address" />
          <textarea value={form.headers} onChange={e => onEdit({ headers: e.target.value })} spellCheck={false} rows={2}
            placeholder="Authorization: Bearer …  (one header per line)" className={inputClass} aria-label="Headers" />
        </>
      ) : (
        <input value={form.commandLine} onChange={e => onEdit({ commandLine: e.target.value })} spellCheck={false}
          placeholder="npx -y @drawio/mcp" className={inputClass} aria-label="Command line" />
      )}
      <details className="text-[12px] text-muted">
        <summary className="cursor-pointer">Environment, approval, tools</summary>
        <div className="mt-2 space-y-2">
          <textarea value={form.env} onChange={e => onEdit({ env: e.target.value })} spellCheck={false} rows={2}
            placeholder="NAME=value (one per line). Values of names with KEY/TOKEN/SECRET are not shown again."
            className={inputClass} aria-label="Environment" />
          {form.kind === 'command' && (
            <input value={form.cwd} onChange={e => onEdit({ cwd: e.target.value })} spellCheck={false}
              placeholder="Working folder (optional)" className={inputClass} aria-label="Working folder" />
          )}
          <div className="flex flex-wrap gap-2">
            <select value={form.approval} onChange={e => onEdit({ approval: e.target.value })} className={selectClass} aria-label="Approval">
              {Object.entries(APPROVAL_LABELS).map(([id, text]) => <option key={id} value={id}>{text}</option>)}
            </select>
            <input value={form.timeout} onChange={e => onEdit({ timeout: e.target.value })} inputMode="numeric"
              className={`${fieldClass} w-28`} aria-label="Timeout (s)" title="Seconds per tool call" />
          </div>
          <input value={form.tools} onChange={e => onEdit({ tools: e.target.value })} spellCheck={false}
            placeholder="Only these tools (comma separated; empty = all)" className={inputClass} aria-label="Tool allowlist" />
          <p className="text-faint">Auto-approve mode never asks. Local paths in tool arguments always follow the allowed folders.</p>
        </div>
      </details>
      <p className={`text-[12px] ${TONES[label.tone] || 'text-muted'}`}>{label.text}</p>
      {status?.tools?.length > 0 && (
        <details className="text-[12px] text-muted">
          <summary className="cursor-pointer">Tools ({status.tools.length})</summary>
          <ul className="mt-1 space-y-0.5">
            {status.tools.map(tool => (
              <li key={tool.full_name}>
                <span className="font-mono text-text-default">{tool.name}</span>
                {tool.read_only && <span className="text-faint"> (read-only)</span>}
                {tool.description && <span className="text-faint">: {tool.description}</span>}
              </li>
            ))}
          </ul>
        </details>
      )}
      {status?.log_tail && (
        <details className="text-[12px] text-muted">
          <summary className="cursor-pointer">Server log ({status.log})</summary>
          <pre className="mt-1 max-h-40 overflow-auto text-[11px] font-mono text-text-default bg-surface border border-line rounded p-2 whitespace-pre-wrap break-all">{status.log_tail}</pre>
        </details>
      )}
    </div>
  )
}
