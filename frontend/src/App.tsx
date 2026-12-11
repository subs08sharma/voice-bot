import { AudioLines, Circle, Headphones, Mic, MicOff, PhoneOff, Play, RotateCcw, Waves } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { request } from './api'
import { ConfigurationPanel } from './ConfigurationPanel'
import { Diagnostics } from './Diagnostics'
import type { Capabilities, Configuration } from './types'
import { useConversation } from './useConversation'

export function App() {
  const conversation = useConversation()
  const [defaults, setDefaults] = useState<Configuration>()
  const [draft, setDraft] = useState<Configuration>()
  const [capabilities, setCapabilities] = useState<Capabilities>()
  const [error, setError] = useState('')
  const [devices, setDevices] = useState<MediaDeviceInfo[]>([])
  const [deviceId, setDeviceId] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const endTranscript = useRef<HTMLDivElement>(null)
  const endText = conversation.snapshot?.transcript.at(-1)?.text
  const partial = conversation.snapshot?.partial

  useEffect(() => {
    let active = true
    Promise.all([request<Configuration>('/api/config/defaults'), request<Capabilities>('/api/config/capabilities')])
      .then(([settings, available]) => {
        if (!active) return
        setDefaults(settings)
        setDraft(settings)
        setCapabilities(available)
      }).catch(cause => { if (active) setError(String(cause)) })
    return () => { active = false }
  }, [])

  useEffect(() => {
    const media = navigator.mediaDevices
    if (!media) return
    let active = true
    const enumerate = () => {
      void media.enumerateDevices()
        .then(all => { if (active) setDevices(all.filter(item => item.kind === 'audioinput')) })
        .catch(() => { if (active) setDevices([]) })
    }
    enumerate()
    media.addEventListener('devicechange', enumerate)
    return () => { active = false; media.removeEventListener('devicechange', enumerate) }
  }, [conversation.mediaState])

  useEffect(() => { endTranscript.current?.scrollIntoView({ block: 'nearest' }) }, [endText, partial])

  const session = conversation.snapshot
  const current = conversation.connection
  const status = session?.configuration_status
  const providerMissing = capabilities
    ? [...new Set([...capabilities.missing, ...capabilities.stt_providers[draft?.stt.provider ?? 'cartesia'].missing])]
    : []
  const waiting = submitting || status?.state === 'pending' || status?.state === 'applying' || status?.state === 'rolling_back'
  const who = conversation.active
  const connected = conversation.mediaState === 'connected'
  const perform = async (action: () => Promise<void>) => {
    setSubmitting(true)
    setError('')
    try { await action() } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setSubmitting(false) }
  }

  return <div className="page">
    <header className="top">
      <div className="brand"><span className="brand-mark"><AudioLines size={22} /></span><span>Voice lab</span></div>
      <div className="header-state">
        <span className={`connection ${connected ? 'on' : ''}`}><Circle size={7} fill="currentColor" />
          {conversation.mediaState.replaceAll('_', ' ')}</span>
        <span className="header-divider" /><span className="header-meta">Telemetry {current ? conversation.telemetry : 'offline'}</span>
      </div>
    </header>
    <main>
      <div className="page-heading">
        <div><h1>Voice AI Playground</h1><p>Run a voice conversation and inspect where each millisecond goes.</p></div>
        <div className="target-label"><span>SUBSTANTIVE RESPONSE TARGET</span><strong>&lt; 500 <small>ms</small></strong></div>
      </div>
      {(conversation.error || error) && <div className="banner error" role="alert">{conversation.error || error}
        <button aria-label="Dismiss error" onClick={() => { setError(''); conversation.clearError() }}>×</button></div>}
      {providerMissing.length > 0 && <div className="banner" role="status">
        <strong>Provider setup required.</strong> Set {providerMissing.join(', ')} on the server to start a conversation.
      </div>}
      <div className="workspace">
        {draft && defaults && capabilities
          ? <ConfigurationPanel value={draft} defaults={defaults} capabilities={capabilities} live={Boolean(current)}
              update={setDraft} applying={Boolean(waiting || !session)} apply={() => void perform(() => conversation.apply(draft))} />
          : <aside className="panel config"><div className="panel-heading"><h2>Configuration</h2></div><p className="loading">Loading provider settings…</p></aside>}
        <section className="panel conversation">
          <div className="panel-heading"><Headphones size={17} /><h2>Voice conversation</h2>
            <button title="Reset conversation" className="icon-button heading-extra" aria-label="Reset conversation"
              disabled={!session || !current || Boolean(waiting)} onClick={() => void perform(conversation.reset)}><RotateCcw size={15} /></button></div>
          <div className="participants">
            <div className={`person ${current && who.includes(current.human_id) ? 'speaking' : ''}`}>
              <div className="person-icon">{conversation.muted ? <MicOff size={20} /> : <Mic size={20} />}</div>
              <div><strong>You</strong><small>{conversation.muted ? 'Microphone muted' : connected ? 'Microphone live' : 'Microphone off'}</small></div>
            </div>
            <div className={`person agent ${current && who.includes(current.agent_id) ? 'speaking' : ''}`}>
              <div className="person-icon"><AudioLines size={20} /></div>
              <div><strong>Voice agent</strong><small>{current ? session?.agent_state ?? 'connecting' : 'Standing by'}</small></div>
            </div>
          </div>
          <div className="transcript-heading"><h3>Transcript</h3>
            {session?.configuration && <small>Revision {session.effective_revision} · {session.configuration.eager_enabled ? 'Eager' : 'Baseline'}</small>}
          </div>
          <div className="transcript" aria-label="Conversation transcript" role="log" aria-live="polite">
            {!endText && !partial && <div className="empty">
              <div className="empty-mark"><Waves size={32} strokeWidth={1.3} /></div>
              <h3>{connected ? session?.state === 'active' ? 'Ready when you are' : 'Connecting to the agent' : 'Start a conversation'}</h3>
              <p>{connected ? 'Speak into your microphone. The transcript and timings will appear here.' : 'Choose your settings, then join with your microphone.'}</p>
            </div>}
            {session?.transcript.map((line, index) => <div className={`transcript-line ${line.speaker}`} key={`${line.turn_id}-${index}`}>
              <small>{line.speaker === 'human' ? 'You' : 'Voice agent'}{line.interrupted ? ' · interrupted' : ''}</small>
              <p>{line.text}</p>
            </div>)}
            {partial && <div className="transcript-line human partial"><small>You · partial</small><p>{partial}</p></div>}
            <div ref={endTranscript} />
          </div>
          <div ref={conversation.audioContainer} hidden />
          <div className="call-controls">
            <label className="microphone-select"><Mic size={15} /><select aria-label="Microphone device" value={deviceId}
              onChange={event => { setDeviceId(event.target.value); void conversation.switchDevice(event.target.value) }}>
              <option value="">Default microphone</option>
              {devices.filter(device => device.deviceId && device.deviceId !== 'default').map((device, index) =>
                <option key={device.deviceId} value={device.deviceId}>{device.label || `Microphone ${index + 1}`}</option>)}
            </select></label>
            {current ? <div className="call-buttons">
              <button className="ghost" disabled={!connected} onClick={() => void conversation.setMicrophone()}>
                {conversation.muted ? <MicOff size={15} /> : <Mic size={15} />}{conversation.muted ? 'Unmute' : 'Mute'}</button>
              <button className="end-call" disabled={conversation.busy} onClick={() => void conversation.end()}><PhoneOff size={15} /> End</button>
            </div> : <button className="primary" disabled={!draft || conversation.busy || providerMissing.length > 0}
              onClick={() => draft && void conversation.start(draft, deviceId)}><Play size={15} fill="currentColor" />
              {conversation.busy ? 'Joining…' : 'Join conversation'}</button>}
          </div>
          {current && conversation.needsAudio && <div className="call-message"><button className="ghost" onClick={() => void conversation.resumeAudio()}>Enable audio playback</button></div>}
          {status && <div className="call-message" role="status">
            Configuration {status.state.replaceAll('_', ' ')} · revision {status.revision}
            {session && session.desired_revision !== session.effective_revision && ` · desired r${session.desired_revision} · effective ${session.effective_revision === null ? 'pending' : `r${session.effective_revision}`}`}
            {status.reason ? ` · ${status.reason}` : ''}
          </div>}
        </section>
        <Diagnostics snapshot={session} events={conversation.events} network={conversation.network} playbackEstimate={conversation.playbackEstimate} />
      </div>
      <footer className="footer">
        <span>{session ? `Session ${session.session_id.slice(0, 8)} · revision ${session.revision}` : 'No active session'}</span>
        <span>{session ? Object.entries(session.providers).map(([name, state]) => `${name} ${state}`).join(' · ') : `LiveKit · ${draft?.stt.provider === 'deepgram' ? 'Flux' : 'Ink-2'} · ${capabilities?.llm_backend === 'groq' ? 'Groq' : 'OpenRouter'} · Sonic`}</span>
        {session && <span>{session.metrics.completed} turns · {session.metrics.requests} requests · {session.metrics.interruptions} interruptions</span>}
      </footer>
    </main>
  </div>
}
