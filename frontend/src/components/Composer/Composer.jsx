import { useEffect, useLayoutEffect, useState, useRef } from 'react'
import { useApp } from '../../context/AppContext'
import useApi from '../../hooks/useApi'
import { isSlashCommand, SUGGESTED_SLASH_COMMANDS } from '../../constants'
import ComposerToolbar from './ComposerToolbar'
import { api, startAgentRun } from '../../api'
import { agentInvocation } from '../../agentRunState'
import { errorLines } from '../../agentUi'
import useAgentProfiles from '../../hooks/useAgentProfiles'
import useSessionTree from '../../hooks/useSessionTree'
import { hostStorageKey } from '../../fleet'
import { audioBlobToWav } from '../../audioWav'
import { continueList, toggleMarker } from '../../textFormat'
import { keepCaretVisible } from '../../caretScroll'
import { acpAgentEnabled, isAcpProvider, signInNotice } from '../../acpAgents'
import useAcpStatus from '../../hooks/useAcpStatus'

// Formatting is appearance only: markers are stripped before the model sees
// the message (see textFormat.js). Underline uses ++ because __ is common in
// code and file names.
const FORMATS = [
  { key: 'b', marker: '**', label: 'B', title: 'Bold (Ctrl/Cmd+B)', className: 'font-bold' },
  { key: 'i', marker: '*', label: 'I', title: 'Italic (Ctrl/Cmd+I)', className: 'italic' },
  { key: 'u', marker: '++', label: 'U', title: 'Underline (Ctrl/Cmd+U)', className: 'underline' },
  { key: 'x', shift: true, marker: '~~', label: 'S', title: 'Strikethrough (Ctrl/Cmd+Shift+X)', className: 'line-through' },
]

export default function Composer() {
  const { state, dispatch } = useApp()
  const acpStatus = useAcpStatus(state.currentSessionId, state.currentProvider, state.isRunning)
  const acpNotice = signInNotice(acpStatus)
  const acpCommands = acpStatus?.commands || []
  const profiles = useAgentProfiles()
  const tree = useSessionTree()
  const [agentIndex, setAgentIndex] = useState(0)
  const { sendMessage, sendSilentCommand, cancelRun } = useApi()
  const [input, setInput] = useState('')
  const agentOptions = /^@[a-z0-9-]*$/.test(input) ? profiles.filter(p=>!p.errors.length && p.ready !== false && p.name.startsWith(input.slice(1))) : []
  const [attachments, setAttachments] = useState([])
  const [attachmentError, setAttachmentError] = useState('')
  const [audioError, setAudioError] = useState('')
  const [recording, setRecording] = useState(false)
  const [transcribing, setTranscribing] = useState(false)
  const [recordingElapsed, setRecordingElapsed] = useState(0)
  const [stashesOpen, setStashesOpen] = useState(false)
  const [sending, setSending] = useState(false)
  const [stashArmed, setStashArmed] = useState(false)
  const [sendTick, setSendTick] = useState(0)
  const sendRestoredRef = useRef(false)
  const previousDraftRef = useRef(null)
  const holdTimerRef = useRef(null)
  const stashArmedRef = useRef(false)
  const stashDialogRef = useRef(null)
  // Stash responses may land after the user switches threads; only apply
  // them to the thread that is still open.
  const currentSessionRef = useRef(state.currentSessionId)
  currentSessionRef.current = state.currentSessionId
  const inputRef = useRef(null)
  const fileRef = useRef(null)
  const mediaRecorderRef = useRef(null)
  const audioChunksRef = useRef([])
  const audioStreamRef = useRef(null)
  const recordingStartedAtRef = useRef(0)
  const audioContextRef = useRef(null)
  const waveformRafRef = useRef(0)
  const waveformCanvasRef = useRef(null)
  const discardRecordingRef = useRef(false)

  useLayoutEffect(() => {
    resizeInput()
  }, [input])

  useEffect(() => {
    if (!state.currentSessionId) return
    setInput(localStorage.getItem(draftKey(state.activeHostId, state.currentSessionId)) || '')
    setAttachments([])
    setAudioError('')
  }, [state.currentSessionId])

  useEffect(() => {
    if (!state.currentSessionId) return
    localStorage.setItem(draftKey(state.activeHostId, state.currentSessionId), input)
  }, [state.currentSessionId, input])

  // Copy / Resend / Edit hand a prompt back through the store. Copy and Edit only
  // fill the box (after a draft already being typed, which is kept). Resend then
  // sends it through handleSend, so every normal guard applies (provider checks,
  // queueing); a draft that was being typed is put back once the send went through.
  const restoreRequest = state.draftRestore
  useEffect(() => {
    if (!restoreRequest || restoreRequest.sessionId !== state.currentSessionId) return
    dispatch({ type: 'CLEAR_DRAFT_RESTORE' })
    if (restoreRequest.send) {
      previousDraftRef.current = { input, attachments }
      sendRestoredRef.current = true
    }
    // replace: a command from the Commands tab overwrites the text but keeps attachments.
    const keepDraft = !restoreRequest.send && !restoreRequest.replace && (input.trim() || attachments.length)
    setInput(keepDraft && input.trim() ? `${input.trimEnd()}\n\n${restoreRequest.text || ''}` : (restoreRequest.text || ''))
    setAttachments(restoreRequest.replace ? attachments
      : keepDraft ? [...attachments, ...(restoreRequest.attachments || [])] : (restoreRequest.attachments || []))
    setAttachmentError('')
    setSendTick(tick => tick + 1)
    if (restoreRequest.replace) requestAnimationFrame(() => inputRef.current?.focus())
  }, [restoreRequest])

  useEffect(() => {
    if (!sendRestoredRef.current) return
    sendRestoredRef.current = false
    const previous = previousDraftRef.current
    previousDraftRef.current = null
    handleSend().then(sent => {
      if (sent && previous && (previous.input.trim() || previous.attachments.length)) {
        setInput(previous.input)
        setAttachments(previous.attachments)
      }
    })
  }, [sendTick])

  useEffect(() => {
    if (!recording) return
    const timer = window.setInterval(() => {
      const started = recordingStartedAtRef.current || Date.now()
      setRecordingElapsed(Math.max(0, Math.floor((Date.now() - started) / 1000)))
    }, 500)
    return () => window.clearInterval(timer)
  }, [recording])

  useEffect(() => {
    return () => {
      stopAudioTracks()
    }
  }, [])

  useEffect(() => {
    if (stashesOpen) stashDialogRef.current?.showModal()
    else stashDialogRef.current?.close()
  }, [stashesOpen])

  useEffect(() => {
    clearTimeout(holdTimerRef.current)
    stashArmedRef.current = false
    setStashArmed(false)
    setStashesOpen(false)
    return () => clearTimeout(holdTimerRef.current)
  }, [state.currentSessionId])

  if (!state.currentSessionId) return null

  const audioAvailable = state.audioEnabled && typeof navigator !== 'undefined' && !!navigator.mediaDevices?.getUserMedia && typeof MediaRecorder !== 'undefined'

  function resizeInput() {
    const el = inputRef.current
    if (!el) return
    const max = Math.round(window.innerHeight * 0.32)
    const min = 52
    const top = el.scrollTop
    el.style.height = 'auto'
    el.style.height = `${Math.min(Math.max(el.scrollHeight, min), max)}px`
    // Collapsing to 'auto' loses the scroll position; restore it, then make
    // sure the caret (a new line from Shift+Enter, say) is in view.
    el.scrollTop = top
    keepCaretVisible(el)
  }

  async function stashPrompt() {
    if (!input.trim()) return
    const sid = state.currentSessionId
    const meta = await api('POST', `/api/sessions/${encodeURIComponent(sid)}/stash`, { text: input })
    if (currentSessionRef.current === sid) dispatch({ type: 'UPDATE_SESSION_META', payload: meta })
    return meta
  }

  function cancelHold() {
    clearTimeout(holdTimerRef.current)
    stashArmedRef.current = false
    setStashArmed(false)
  }

  async function handleArrowClick() {
    const shouldStash = stashArmedRef.current
    cancelHold()
    if (!shouldStash) return handleSend()
    setSending(true)
    try {
      await stashPrompt()
      setInput('')
    } catch (err) { setAttachmentError(err.detail || err.message) }
    finally { setSending(false) }
  }

  async function removeStashedPrompt(promptId) {
    const sid = state.currentSessionId
    try {
      const meta = await api('DELETE', `/api/sessions/${encodeURIComponent(sid)}/stash/${encodeURIComponent(promptId)}`)
      if (currentSessionRef.current === sid) dispatch({ type: 'UPDATE_SESSION_META', payload: meta })
    } catch (err) { setAttachmentError(err.detail || err.message) }
  }

  async function handleSend() {
    const text = input.trim()
    if (!text && attachments.length === 0) return
    if (sending) return
    // `@agent request` starts a separate routine-agent run, even while this
    // session is busy; its card appears here once the run has started.
    const invocation = agentInvocation(text, profiles)
    if (invocation) {
      if (attachments.length) { setAttachmentError('Agent calls accept text only.'); return }
      const profile = profiles.find(p => p.name === invocation.name)
      if (profile && (profile.errors.length || profile.ready === false)) {
        setAttachmentError(`@${profile.name} is not ready: ${(profile.disabled_reasons || profile.errors).join('; ')}`)
        return
      }
      const sid = state.currentSessionId
      setSending(true)
      try {
        await startAgentRun(invocation.name, {
          text: invocation.text || 'Run this agent.',
          parent_session_id: sid,
          working_directory: state.currentWorkspaceRoot,
        })
        await tree.loadTree()
        setInput(''); setAttachmentError('')
        localStorage.removeItem(draftKey(state.activeHostId, sid))
        requestAnimationFrame(resizeInput)
        return true
      } catch (e) {
        setAttachmentError(`Could not start @${invocation.name}: ${errorLines(e).join('; ')}`)
      } finally { setSending(false) }
      return false
    }
    if (state.isRunning && isSlashCommand(text)) {
      dispatch({ type: 'APPEND_STAGE_ITEM', payload: { type: 'error', text: 'Slash commands can only run when the agent is idle.' } })
      return
    }
    if (state.currentProvider === 'codex-cli') {
      dispatch({
        type: 'OPEN_CONFIRM',
        payload: {
          title: 'Migrate provider?',
          message: 'This thread uses the legacy Codex CLI provider. Your current message will stay in the composer; send it again after migration completes.',
          confirmLabel: 'Migrate',
          onConfirm: () => sendSilentCommand(state.currentSessionId, '/model codex'),
        },
      })
      return
    }
    const currentUnavailable =
      (state.currentProvider === 'native' && !state.nativeEnabled)
      || (state.currentProvider === 'codex-app-server' && !state.codexAppServerEnabled)
      || (state.currentProvider === 'claude-agent' && !state.claudeAgentEnabled)
      || (isAcpProvider(state.currentProvider) && !acpAgentEnabled(state, state.currentProvider))
    if (currentUnavailable) {
      const fallback = state.nativeEnabled
        ? { command: 'native', label: 'Native' }
        : state.codexAppServerEnabled
          ? { command: 'codex', label: 'Codex' }
          : state.claudeAgentEnabled
            ? { command: 'claude', label: 'Claude' }
            : null
      if (!fallback) {
        dispatch({ type: 'APPEND_STAGE_ITEM', payload: { type: 'error', text: 'No authenticated provider is available. Re-run setup or configure a provider.' } })
        return
      }
      dispatch({
        type: 'OPEN_CONFIRM',
        payload: {
          title: `Switch to ${fallback.label}?`,
          message: 'The current provider is unavailable. Your message will stay in the composer; send it again after migration completes.',
          confirmLabel: 'Switch',
          onConfirm: () => sendSilentCommand(state.currentSessionId, `/model ${fallback.command}`),
        },
      })
      return
    }
    const sid = state.currentSessionId
    setSending(true)
    try {
      const result = await sendMessage(sid, text, attachments, 'queue')
      if (result && result.status !== 'blocked') {
        setInput(''); setAttachments([]); setAttachmentError('')
        localStorage.removeItem(draftKey(state.activeHostId, sid))
        requestAnimationFrame(resizeInput)
        return true
      }
    } finally { setSending(false) }
    return false
  }

  async function fileToPayload(file) {
    if (file.size > 10 * 1024 * 1024) {
      throw new Error(`${file.name || 'Attachment'} is larger than 10 MB.`)
    }
    const data = file.type.startsWith('image/') ? await resizeImage(file) : await blobToDataUrl(file)
    return {
      data,
      mime: data.slice(5, data.indexOf(';')) || file.type || 'application/octet-stream',
      name: file.name || 'attachment',
    }
  }

  async function addFiles(fileList) {
    setAttachmentError('')
    const files = [...fileList]
    if (!files.length) return
    const remaining = Math.max(0, 4 - attachments.length)
    if (files.length > remaining) setAttachmentError('Maximum 4 attachments per message.')
    try {
      const payloads = (await Promise.all(files.slice(0, remaining).map(fileToPayload))).filter(Boolean)
      setAttachments(current => [...current, ...payloads])
    } catch (err) {
      setAttachmentError(err.message || 'Failed to read attachment.')
    }
  }

  function handlePaste(e) {
    const files = [...(e.clipboardData?.files || [])]
    if (files.length > 0) {
      e.preventDefault()
      addFiles(files)
    }
  }

  function handleDrop(e) {
    e.preventDefault()
    addFiles(e.dataTransfer.files || [])
  }

  function removeAttachment(index) {
    setAttachments(current => current.filter((_, i) => i !== index))
  }

  function insertTranscription(text) {
    const transcript = (text || '').trim()
    if (!transcript) return
    setInput(current => {
      if (!current.trim()) return transcript
      return `${current.trimEnd()}\n\n${transcript}`
    })
    requestAnimationFrame(() => {
      inputRef.current?.focus()
      resizeInput()
    })
  }

  function stopAudioTracks() {
    audioStreamRef.current?.getTracks?.().forEach(track => track.stop())
    audioStreamRef.current = null
    cancelAnimationFrame(waveformRafRef.current)
    waveformRafRef.current = 0
    audioContextRef.current?.close?.().catch(() => {})
    audioContextRef.current = null
  }

  function startWaveform(stream) {
    const AudioContextImpl = window.AudioContext || window.webkitAudioContext
    if (!AudioContextImpl) return
    const audioContext = new AudioContextImpl()
    audioContextRef.current = audioContext
    const analyser = audioContext.createAnalyser()
    analyser.fftSize = 256
    audioContext.createMediaStreamSource(stream).connect(analyser)
    const data = new Uint8Array(analyser.frequencyBinCount)

    const draw = () => {
      const canvas = waveformCanvasRef.current
      if (canvas && audioContextRef.current) {
        const ctx = canvas.getContext('2d')
        analyser.getByteFrequencyData(data)
        const { width, height } = canvas
        ctx.clearRect(0, 0, width, height)
        const bars = 28
        const step = Math.floor(data.length / bars) || 1
        const barWidth = width / bars
        ctx.fillStyle = getComputedStyle(document.documentElement)
          .getPropertyValue('--color-danger').trim() || '#ef4444'
        for (let i = 0; i < bars; i++) {
          const value = data[i * step] / 255
          const barHeight = Math.max(2, value * height)
          ctx.globalAlpha = 0.45 + value * 0.55
          ctx.fillRect(i * barWidth + 1, (height - barHeight) / 2, barWidth - 2, barHeight)
        }
        ctx.globalAlpha = 1
      }
      waveformRafRef.current = requestAnimationFrame(draw)
    }
    waveformRafRef.current = requestAnimationFrame(draw)
  }

  async function startRecording() {
    if (!audioAvailable || recording || transcribing) return
    setAudioError('')
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true })
      audioStreamRef.current = stream
      audioChunksRef.current = []
      const mimeType = preferredAudioMimeType()
      const recorder = new MediaRecorder(stream, mimeType ? { mimeType } : undefined)
      mediaRecorderRef.current = recorder
      recorder.ondataavailable = event => {
        if (event.data?.size) audioChunksRef.current.push(event.data)
      }
      recorder.onerror = event => {
        setAudioError(event.error?.message || 'Audio recording failed.')
        setRecording(false)
        stopAudioTracks()
      }
      recorder.onstop = () => {
        const chunks = audioChunksRef.current
        const discarded = discardRecordingRef.current
        audioChunksRef.current = []
        discardRecordingRef.current = false
        stopAudioTracks()
        setRecording(false)
        setRecordingElapsed(0)
        if (discarded) return
        if (!chunks.length) {
          setAudioError('No audio was recorded.')
          return
        }
        const type = recorder.mimeType || mimeType || 'audio/webm'
        transcribeAudioBlob(new Blob(chunks, { type }))
      }
      recordingStartedAtRef.current = Date.now()
      discardRecordingRef.current = false
      setRecordingElapsed(0)
      setRecording(true)
      startWaveform(stream)
      recorder.start(1000)
    } catch (err) {
      setAudioError(err.message || 'Microphone access failed.')
      setRecording(false)
      stopAudioTracks()
    }
  }

  function stopRecording() {
    const recorder = mediaRecorderRef.current
    if (recorder && recorder.state !== 'inactive') {
      recorder.stop()
    }
  }

  function discardRecording() {
    discardRecordingRef.current = true
    stopRecording()
  }

  async function transcribeAudioBlob(blob) {
    setTranscribing(true)
    setAudioError('')
    try {
      const uploadBlob = state.audioProcessor === 'api' ? await audioBlobToWav(blob) : blob
      const mime = uploadBlob.type || 'audio/webm'
      const extension = audioExtension(mime)
      const data = await blobToDataUrl(uploadBlob)
      const result = await api('POST', '/api/audio/transcribe', {
        session_id: state.currentSessionId,
        data,
        mime,
        name: `composer-recording.${extension}`,
      })
      insertTranscription(result?.text || '')
    } catch (err) {
      setAudioError(err.detail || err.message || 'Transcription failed.')
    } finally {
      setTranscribing(false)
    }
  }

  // Apply an edit computed from the textarea's value, then restore the caret.
  function applyEdit(result) {
    if (!result) return false
    setInput(result.value)
    requestAnimationFrame(() => {
      const el = inputRef.current
      if (!el) return
      el.focus()
      el.setSelectionRange(result.start ?? result.cursor, result.end ?? result.cursor)
      resizeInput()
    })
    return true
  }

  function applyFormat(marker) {
    const el = inputRef.current
    if (!el || sending) return
    applyEdit(toggleMarker(el.value, el.selectionStart, el.selectionEnd, marker))
  }

  function handleKeyDown(e) {
    if (e.isComposing || e.nativeEvent?.isComposing) return
    if (agentOptions.length && ['ArrowDown', 'ArrowUp', 'Tab', 'Enter'].includes(e.key) && !e.shiftKey) {
      e.preventDefault()
      if (e.key === 'ArrowDown') setAgentIndex(i => (i + 1) % agentOptions.length)
      else if (e.key === 'ArrowUp') setAgentIndex(i => (i - 1 + agentOptions.length) % agentOptions.length)
      else { setInput('@' + agentOptions[agentIndex % agentOptions.length].name + ' '); setAgentIndex(0) }
      return
    }
    if ((e.metaKey || e.ctrlKey) && !e.altKey) {
      const format = FORMATS.find(f => f.key === e.key.toLowerCase() && Boolean(f.shift) === e.shiftKey)
      if (format) {
        e.preventDefault()
        applyFormat(format.marker)
        return
      }
    }
    if (e.key === 'Enter' && e.shiftKey && !e.metaKey && !e.ctrlKey) {
      // Shift+Enter continues a list ((a) → (b), i) → ii)) or indents after
      // a line ending in ":"; elsewhere it is a plain new line.
      const el = e.currentTarget
      if (el.selectionStart === el.selectionEnd && applyEdit(continueList(el.value, el.selectionStart))) {
        e.preventDefault()
      }
      return
    }
    if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
      e.preventDefault()
      handleSend()
      return
    }
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      handleSend()
    }
  }

  return (
    <div className="px-9 pt-2 pb-4">
      <div className="max-w-[min(clamp(1100px,72cqw,1460px),calc(100cqw-2rem))] mx-auto">
        <div>
          <div className="min-w-0">
            <textarea
              ref={inputRef}
              value={input}
              onChange={e => setInput(e.target.value)}
              onKeyDown={handleKeyDown}
              onPaste={handlePaste}
              onDrop={handleDrop}
              onDragOver={e => e.preventDefault()}
              disabled={sending}
              placeholder={state.currentMeta?.kind === 'agent_run' ? "Follow up on this run…" : "Reply, or type / for commands"}
              rows={1}
              className="w-full min-h-[56px] max-h-[32vh] resize-y bg-transparent border border-line rounded-xl px-4 py-3 text-[14.5px] leading-6 text-text-default placeholder:text-faint outline-none focus:border-accent transition-colors disabled:opacity-50"
            />
            {!!agentOptions.length && <div role="listbox" aria-label="Agents" className="mt-2 border border-line rounded-lg overflow-hidden">{agentOptions.map((p,n)=><button key={p.name} type="button" role="option" aria-selected={n===agentIndex%agentOptions.length} onClick={()=>{setInput('@'+p.name+' ');inputRef.current?.focus()}} className={`block w-full text-left p-2 text-sm ${n===agentIndex%agentOptions.length?'bg-accent-soft text-accent':'text-text-default'}`}>@{p.name}<span className="ml-2 text-faint">{p.description}</span></button>)}</div>}
            {acpNotice && (
              <p role="status" className="mt-2 text-[12.5px] text-warn">{acpNotice}</p>
            )}
            {input.startsWith('/') && !!acpCommands.length && (
              <div className="mt-2 flex flex-wrap items-baseline gap-1.5">
                <span className="text-[12px] text-muted">{acpStatus.label}:</span>
                {acpCommands
                  .filter(cmd => input.trim() === '/' || cmd.name.startsWith(input.trim().split(/\s/)[0]))
                  .map(cmd => (
                    <button
                      key={cmd.name}
                      type="button"
                      title={cmd.description}
                      onClick={() => setInput(`${cmd.name} `)}
                      className="text-[12px] text-faint underline decoration-line underline-offset-4 hover:text-accent"
                    >
                      {cmd.name}
                    </button>
                  ))}
              </div>
            )}
            {input.startsWith('/') && (
              <div className="mt-2 flex flex-wrap gap-1.5">
                {SUGGESTED_SLASH_COMMANDS.map(cmd => (
                  <button
                    key={cmd}
                    type="button"
                    onClick={() => setInput(cmd)}
                    className="text-[12px] text-faint underline decoration-line underline-offset-4 hover:text-accent"
                  >
                    {cmd}
                  </button>
                ))}
              </div>
            )}
          </div>
          <input
            ref={fileRef}
            type="file"
            multiple
            className="hidden"
            onChange={e => {
              addFiles(e.target.files || [])
              e.target.value = ''
            }}
          />
        </div>
        {!!state.currentMeta?.prompt_stash?.length && <button type="button"
          onClick={() => setStashesOpen(true)}
          className="mt-2 flex w-full min-w-0 items-center gap-2 text-left text-[12px] text-muted hover:text-accent">
          <span className="shrink-0">Saved ({state.currentMeta.prompt_stash.length})</span>
          <span className="truncate">{state.currentMeta.prompt_stash.at(-1).text.replace(/\s+/g, ' ')}</span>
        </button>}
        <dialog ref={stashDialogRef} onCancel={() => setStashesOpen(false)} onClose={() => setStashesOpen(false)}
          aria-labelledby="saved-prompts-title"
          className="fixed inset-0 m-auto w-[min(640px,calc(100vw-2rem))] max-h-[75vh] overflow-auto rounded-xl border border-line bg-surface p-5 text-text-default backdrop:bg-overlay">
          <div className="mb-4 flex items-center justify-between">
            <h2 id="saved-prompts-title" className="text-[16px] font-medium">Saved prompts</h2>
            <button type="button" onClick={() => setStashesOpen(false)} aria-label="Close saved prompts" className="text-muted hover:text-accent">✕</button>
          </div>
          {!(state.currentMeta?.prompt_stash || []).length && <p className="text-[13px] text-muted">Hold the send arrow to stash a prompt.</p>}
          {[...(state.currentMeta?.prompt_stash || [])].reverse().map(prompt => <div key={prompt.id} className="border-t border-line py-4">
            <p className="whitespace-pre-wrap break-words text-[14px] leading-6">{prompt.text}</p>
            <div className="mt-3 flex gap-4 text-[12px]">
              <button type="button" className="text-accent" onClick={() => { setInput(prompt.text); setStashesOpen(false); inputRef.current?.focus() }}>Use prompt</button>
              <button type="button" className="text-muted hover:text-danger" onClick={() => removeStashedPrompt(prompt.id)}>Delete</button>
            </div>
          </div>)}
        </dialog>
        {attachmentError && <div className="mt-2 text-[12px] text-danger">{attachmentError}</div>}
        {audioError && <div className="mt-2 text-[12px] text-danger">{audioError}</div>}
        {recording && !audioError && (
          <div className="mt-2 flex items-center gap-3 rounded-lg border border-danger/30 bg-danger-soft px-3 py-1.5 text-[12px] text-muted animate-scale-in">
            <span className="h-2 w-2 shrink-0 rounded-full bg-danger animate-pulse-fast" aria-hidden="true" />
            <canvas ref={waveformCanvasRef} width={168} height={26} className="h-[26px] w-[168px] shrink-0" aria-hidden="true" />
            <span className="font-mono tabular-nums text-text-default">{formatDuration(recordingElapsed)}</span>
            <span className="flex-1" />
            <button
              type="button"
              onClick={discardRecording}
              className="shrink-0 rounded border border-line px-2 py-0.5 text-[11px] text-muted hover:text-danger hover:border-danger/50 transition-colors"
              title="Discard recording"
            >
              ✕ Discard
            </button>
            <button
              type="button"
              onClick={stopRecording}
              className="shrink-0 rounded border border-line px-2 py-0.5 text-[11px] text-accent hover:brightness-110 transition"
              title="Finish and transcribe"
            >
              ■ Use
            </button>
          </div>
        )}
        {transcribing && !audioError && (
          <div className="mt-2 flex items-center gap-2 text-[12px] animate-scale-in">
            <span className="spinner" aria-hidden="true" />
            <span className="text-shimmer">Transcribing audio…</span>
          </div>
        )}
        <div className="mt-2">
          {attachments.length > 0 && (
            <div className="mb-2 flex gap-2 overflow-x-auto pb-1">
              {attachments.map((attachment, i) => (
                <div key={`${attachment.name}_${i}`} className="relative shrink-0 w-28 rounded-md border border-line bg-surface p-1">
                  {attachment.mime?.startsWith('image/') ? (
                    <img src={attachment.data} alt={attachment.name} className="h-16 w-full object-cover rounded" />
                  ) : (
                    <div className="flex h-16 w-full items-center justify-center rounded border border-line/70 bg-black/15 px-2 text-center text-[11px] font-medium text-muted">
                      {fileExtension(attachment.name)}
                    </div>
                  )}
                  <div className="mt-1 truncate text-[10px] text-faint" title={attachment.name}>{attachment.name}</div>
                  <button
                    type="button"
                    onClick={() => removeAttachment(i)}
                    className="absolute -top-1.5 -right-1.5 h-5 w-5 rounded-full bg-danger text-white text-[12px] leading-5"
                    aria-label={`Remove ${attachment.name}`}
                  >
                    x
                  </button>
                </div>
              ))}
            </div>
          )}
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
            <ComposerToolbar />
            <div className="ml-auto flex shrink-0 items-center gap-3">
              {state.isRunning && (
                <button
                  type="button"
                  onClick={() => cancelRun(state.currentSessionId)}
                  disabled={state.isCancelling}
                  className="text-[12.5px] text-danger underline decoration-danger/40 underline-offset-4 hover:text-text-bright disabled:opacity-50"
                >
                  {state.isCancelling ? 'Interrupting…' : 'Stop'}
                </button>
              )}
              {state.audioEnabled && (
                <button
                  type="button"
                  onClick={recording ? stopRecording : startRecording}
                  disabled={!audioAvailable || transcribing}
                  className={`h-8 w-8 border rounded-lg transition disabled:opacity-40 flex items-center justify-center ${
                    recording
                      ? 'border-danger text-danger bg-danger-soft animate-rec-ring'
                      : 'border-transparent text-muted hover:text-accent'
                  }`}
                  title={recording ? 'Finish recording and transcribe' : (audioAvailable ? 'Record voice prompt' : 'Audio recording is unavailable in this browser')}
                  aria-label={recording ? 'Finish recording and transcribe' : 'Record voice prompt'}
                >
                  {recording ? (
                    <span className="h-3 w-3 rounded-sm bg-current" aria-hidden="true" />
                  ) : (
                    <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                      <path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z" />
                      <path d="M19 10v2a7 7 0 0 1-14 0v-2" />
                      <path d="M12 19v3" />
                    </svg>
                  )}
                </button>
              )}
              <div className="flex items-center" role="group" aria-label="Text formatting">
                {FORMATS.map(f => (
                  <button
                    key={f.marker}
                    type="button"
                    // Keep the textarea's selection: format on click, not on focus.
                    onMouseDown={e => e.preventDefault()}
                    onClick={() => applyFormat(f.marker)}
                    disabled={sending}
                    title={f.title}
                    aria-label={f.title}
                    className={`h-7 w-6 rounded text-[13px] text-muted hover:text-accent hover:bg-accent-soft transition disabled:opacity-40 ${f.className}`}
                  >
                    {f.label}
                  </button>
                ))}
              </div>
              <button
                type="button"
                onClick={() => fileRef.current?.click()}
                disabled={attachments.length >= 4}
                className="text-[12.5px] text-muted underline decoration-line underline-offset-4 hover:text-accent transition disabled:opacity-40"
                title="Attach files"
              >
                Attach
              </button>
              <button
                onClick={handleArrowClick}
                onPointerDown={e => {
                  if (e.button !== 0 || !input.trim()) return
                  e.currentTarget.setPointerCapture(e.pointerId)
                  holdTimerRef.current = setTimeout(() => {
                    stashArmedRef.current = true
                    setStashArmed(true)
                  }, 550)
                }}
                onPointerUp={() => clearTimeout(holdTimerRef.current)}
                onPointerCancel={cancelHold}
                onKeyDown={e => {
                  if (e.key === 'Escape') cancelHold()
                  if (e.key === 'ArrowDown' && input.trim()) {
                    e.preventDefault()
                    stashArmedRef.current = true
                    setStashArmed(true)
                  }
                }}
                disabled={(!input.trim() && attachments.length === 0) || sending}
                className="h-8 px-4 text-[13px] font-bold text-panel bg-accent rounded-lg hover:opacity-90 transition disabled:opacity-40"
                title="Send · hold to stash (keyboard: Down, then Enter)"
                aria-label={stashArmed ? 'Stash prompt' : state.isRunning ? 'Queue message' : 'Send message'}
              >
                {stashArmed ? 'Stash' : state.isRunning ? 'Queue' : 'Send'}
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  )
}

function preferredAudioMimeType() {
  const candidates = [
    'audio/webm;codecs=opus',
    'audio/webm',
    'audio/mp4',
  ]
  return candidates.find(type => MediaRecorder.isTypeSupported?.(type)) || ''
}

function audioExtension(mime) {
  if (mime === 'audio/wav' || mime === 'audio/x-wav') return 'wav'
  if (mime === 'audio/mp4' || mime === 'audio/x-m4a') return 'm4a'
  if (mime === 'audio/mpeg' || mime === 'audio/mp3') return 'mp3'
  return 'webm'
}

function blobToDataUrl(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onerror = () => reject(new Error('Failed to read audio'))
    reader.onload = () => resolve(reader.result)
    reader.readAsDataURL(blob)
  })
}

function formatDuration(seconds) {
  const mins = Math.floor(seconds / 60)
  const secs = seconds % 60
  return `${mins}:${String(secs).padStart(2, '0')}`
}

function fileExtension(name = '') {
  const ext = String(name).split('.').pop()
  return ext && ext !== name ? ext.slice(0, 8).toUpperCase() : 'FILE'
}

// Session ids are only unique within one machine, so drafts are namespaced by
// host: without it, two hosts' sessions could share a draft.
function draftKey(hostId, sessionId) {
  return hostStorageKey(hostId, `draft:${sessionId}`)
}

function resizeImage(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onerror = () => reject(new Error('Failed to read image'))
    reader.onload = () => {
      const img = new Image()
      img.onerror = () => reject(new Error('Failed to load image'))
      img.onload = () => {
        const maxSide = 2048
        const scale = Math.min(1, maxSide / Math.max(img.width, img.height))
        const canvas = document.createElement('canvas')
        canvas.width = Math.max(1, Math.round(img.width * scale))
        canvas.height = Math.max(1, Math.round(img.height * scale))
        const ctx = canvas.getContext('2d')
        ctx.drawImage(img, 0, 0, canvas.width, canvas.height)
        resolve(canvas.toDataURL('image/jpeg', 0.85))
      }
      img.src = reader.result
    }
    reader.readAsDataURL(file)
  })
}
