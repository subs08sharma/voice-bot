import { AudioLines, Circle, Headphones, Link, Mic, MicOff, PhoneOff, Play, RotateCcw, Waves } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { request } from './api'
import { ConfigurationPanel } from './ConfigurationPanel'
import { Diagnostics } from './Diagnostics'
import type { Capabilities, Configuration, Connection, RoomParticipant } from './types'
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
  const [invite, setInvite] = useState(() => new URLSearchParams(location.hash.slice(1)).get('join') ?? '')
  const [joinMode, setJoinMode] = useState<'direct' | 'create' | 'join'>(() => invite ? 'join' : 'direct')
  const [displayName, setDisplayName] = useState('')
  const [copied, setCopied] = useState(false)
  const endTranscript = useRef<HTMLDivElement>(null)
  const endText = conversation.snapshot?.transcript.at(-1)?.text
  const assistantDraft = conversation.connection ? conversation.snapshot?.assistant_draft : null
  const partial = conversation.snapshot?.partial
  const streams = conversation.snapshot?.group?.streams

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

  useEffect(() => { endTranscript.current?.scrollIntoView({ block: 'nearest' }) },
    [endText, partial, streams, assistantDraft?.text])

  const session = conversation.snapshot
  const current = conversation.connection
  const group = current ? current.mode === 'group' : joinMode !== 'direct'
  const canManage = !current || current.host
  const agentName = session?.participants.find(person => person.role === 'agent')?.name
    ?? (group ? draft?.group.agent_name ?? 'Alex' : 'Voice agent')
  const roster: RoomParticipant[] = group && session?.participants.length ? session.participants : [
    { id: current?.human_id ?? 'local', role: 'human', name: group ? displayName || 'You' : 'You', connected: conversation.mediaState === 'connected' },
    { id: current?.agent_id ?? 'agent', role: 'agent', name: agentName },
  ]
  const inviteLink = current?.invite
    ? `${location.origin}${location.pathname}#join=${encodeURIComponent(current.invite)}` : undefined
  const partials = group && current ? Object.entries(streams ?? {}).filter(([, stream]) => stream.partial) : []
  const status = session?.configuration_status
  const providerMissing = capabilities
    ? [...new Set([...capabilities.missing, ...capabilities.stt_providers[draft?.stt.provider ?? 'cartesia'].missing])]
    : []
  const waiting = submitting || status?.state === 'pending' || status?.state === 'applying' || status?.state === 'rolling_back'
  const who = conversation.active
  const connected = conversation.mediaState === 'connected'
  const start = (config: Configuration) => {
    const mode: Connection['mode'] = group ? 'group' : 'direct'
    setCopied(false)
    void conversation.start(config, deviceId, {
      mode, displayName: displayName.trim(), invite: joinMode === 'join' ? invite.trim() : undefined,
    })
  }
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
      {providerMissing.length > 0 && joinMode !== 'join' && <div className="banner" role="status">
        <strong>Provider setup required.</strong> Set {providerMissing.join(', ')} on the server to start a conversation.
      </div>}
      <div className="workspace">
        {draft && defaults && capabilities
          ? <ConfigurationPanel value={!canManage ? session?.desired_configuration ?? draft : draft}
              defaults={defaults} capabilities={capabilities} live={Boolean(current && canManage)} group={group} readOnly={!canManage || !current && joinMode === 'join'}
              update={setDraft} applying={Boolean(waiting || !session)} apply={() => void perform(() => conversation.apply(draft))} />
          : <aside className="panel config"><div className="panel-heading"><h2>Configuration</h2></div><p className="loading">Loading provider settings…</p></aside>}
        <section className="panel conversation">
          <div className="panel-heading"><Headphones size={17} /><h2>{group ? 'Group room' : 'Voice conversation'}</h2>
            <button title="Reset conversation" className="icon-button heading-extra" aria-label="Reset conversation"
              disabled={!session || !current || !canManage || Boolean(waiting)} onClick={() => void perform(conversation.reset)}><RotateCcw size={15} /></button></div>
          {!current && <div className="room-entry">
            <div className="room-modes" role="group" aria-label="Conversation mode">
              <button className="ghost" aria-pressed={joinMode === 'direct'} onClick={() => setJoinMode('direct')}>One-to-one</button>
              <button className="ghost" aria-pressed={joinMode === 'create'} onClick={() => setJoinMode('create')}>Create group</button>
              <button className="ghost" aria-pressed={joinMode === 'join'} onClick={() => setJoinMode('join')}>Join group</button>
            </div>
            {group && <div className="room-fields">
              <label className="select-row">Display name<input className="field-input" maxLength={40}
                autoComplete="nickname" value={displayName} onChange={event => setDisplayName(event.target.value)} /></label>
              {joinMode === 'join' && <label className="select-row">Invite code or link<input className="field-input"
                value={invite} onChange={event => setInvite(event.target.value.includes('#join=')
                  ? new URLSearchParams(event.target.value.split('#')[1]).get('join') ?? '' : event.target.value)} /></label>}
              <p>Speech is transcribed by AI and contributes to shared conversation context. Wear headphones if you’re in the same physical space.</p>
            </div>}
          </div>}
          {inviteLink && <div className="room-invite">
            <input className="field-input" aria-label="Room invite link" readOnly value={inviteLink} onFocus={event => event.target.select()} />
            <button className="ghost" onClick={() => void navigator.clipboard?.writeText(inviteLink)
              .then(() => setCopied(true)).catch(() => setError('Select the invitation link to copy it.'))}>
              <Link size={14} />{copied ? 'Copied' : 'Copy invite'}</button>
          </div>}
          <div className="participants">
            {roster.map(person => {
              const agent = person.role === 'agent'
              const self = person.id === current?.human_id
              const muted = self ? conversation.muted : person.muted
              const speaking = !muted && (who.includes(person.id) || session?.group?.active_speakers.includes(person.id))
              const media = self ? conversation.mediaState : person.connected ? 'connected' : 'waiting for media'
              const state = agent ? current ? session?.agent_state ?? 'connecting' : 'Standing by'
                : muted ? 'Microphone muted' : media === 'connected' ? 'Microphone live' : media
              const stream = streams?.[person.id]
              return <div key={person.id} className={`person ${agent ? 'agent' : ''} ${speaking ? 'speaking' : ''}`}>
                <div className="person-icon">{agent ? <AudioLines size={20} /> : muted ? <MicOff size={20} /> : <Mic size={20} />}</div>
                <div className="person-name"><strong>{person.name}{group && self ? ' (you)' : ''}</strong><small>{state}{person.host ? ' · host' : ''}</small>
                  {current && stream && <small>STT {stream.state}{stream.effective_revision ? ` · r${stream.effective_revision}` : ''}
                    {stream.effective_revision !== stream.desired_revision ? ` · desired r${stream.desired_revision}` : ''}</small>}</div>
              </div>
            })}
          </div>
          {current && session?.group && <div className="room-floor" role="status">
            <span className={`floor-state ${session.group.floor}`}><Circle size={7} fill="currentColor" />
              {session.group.floor === 'human'
                ? session.group.active_speakers.map(id => roster.find(person => person.id === id)?.name ?? id).join(', ')
                : session.group.floor === 'agent' ? agentName
                : session.group.floor === 'settling' ? 'Floor settling' : 'Floor open'}</span>
            <span>{session.group.response_eligible ? 'Agent response eligible' : 'Agent listening for an invitation'}</span>
          </div>}
          <div className="transcript-heading"><h3>Transcript</h3>
            {session?.configuration && <small>Revision {session.effective_revision} · {session.configuration.eager_enabled ? 'Eager' : 'Baseline'}</small>}
          </div>
          <div className="transcript" aria-label="Conversation transcript" role="log" aria-live="polite">
            {!endText && !assistantDraft && !partial && partials.length === 0 && <div className="empty">
              <div className="empty-mark"><Waves size={32} strokeWidth={1.3} /></div>
              <h3>{connected ? session?.state === 'active' ? 'Ready when you are' : 'Connecting to the agent' : 'Start a conversation'}</h3>
              <p>{connected ? 'Speak into your microphone. The transcript and timings will appear here.' : 'Choose your settings, then join with your microphone.'}</p>
            </div>}
            {session?.transcript.filter(line => line.text).map((line, index) => <div className={`transcript-line ${line.speaker}`} key={line.generation_id ?? line.seq ?? `${line.turn_id}-${index}`}>
              <small>{line.display_name ?? (line.speaker === 'human' ? 'You' : agentName)}{line.interrupted ? ' · interrupted' : ''}</small>
              <p>{line.text}</p>
            </div>)}
            {assistantDraft && !session?.transcript.some(line => line.generation_id === assistantDraft.generation_id) &&
              <div className="transcript-line partial" key={assistantDraft.generation_id} aria-live="off">
                <small>{agentName} · live</small><p>{assistantDraft.text}</p>
              </div>}
            {current && partial && <div className="transcript-line human partial"><small>You · partial</small><p>{partial}</p></div>}
            {partials.map(([id, stream]) => <div key={id} className="transcript-line human partial">
              <small>{roster.find(person => person.id === id)?.name ?? id} · partial</small><p>{stream.partial}</p>
            </div>)}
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
              {group && <button className="ghost" disabled={!connected || streams?.[current.human_id]?.state !== 'connected' || submitting}
                onClick={() => void perform(conversation.address)}>{conversation.addressed ? 'Addressing agent' : `Address ${agentName}`}</button>}
              {group && conversation.mediaState === 'disconnected' && <button className="ghost" disabled={conversation.busy}
                onClick={() => void conversation.reconnect()}>Reconnect</button>}
              <button className="end-call" disabled={conversation.busy} onClick={() => void conversation.end()}><PhoneOff size={15} />{group ? 'Leave' : 'End'}</button>
            </div> : <button className="primary" disabled={!draft || conversation.busy || (joinMode !== 'join' && providerMissing.length > 0)
                || (group && !displayName.trim()) || (joinMode === 'join' && invite.trim().length < 20)}
              onClick={() => draft && start(draft)}><Play size={15} fill="currentColor" />
              {conversation.busy ? 'Joining…' : joinMode === 'create' ? 'Create room' : joinMode === 'join' ? 'Join room' : 'Join conversation'}</button>}
          </div>
          {current && group && canManage && <div className="call-message room-host">
            <button className="end-call" disabled={submitting} onClick={() => {
              if (window.confirm('End this room for everyone?')) void perform(conversation.terminate)
            }}>End room for everyone</button></div>}
          {current && conversation.needsAudio && <div className="call-message"><button className="ghost" onClick={() => void conversation.resumeAudio()}>Enable audio playback</button></div>}
          {status && <div className="call-message" role="status">
            Configuration {status.state.replaceAll('_', ' ')} · revision {status.revision}
            {session && session.desired_revision !== session.effective_revision && ` · desired r${session.desired_revision} · effective ${session.effective_revision === null ? 'pending' : `r${session.effective_revision}`}`}
            {status.reason ? ` · ${status.reason}` : ''}
            {Boolean(status.pending_participants?.length) && ` · waiting for ${status.pending_participants?.map(id => roster.find(person => person.id === id)?.name ?? id).join(', ')}`}
          </div>}
        </section>
        <Diagnostics snapshot={session} events={conversation.events} network={conversation.network}
          playbackEstimate={group ? undefined : conversation.playbackEstimate} />
      </div>
      <footer className="footer">
        <span>{session ? `Session ${session.session_id.slice(0, 8)} · revision ${session.revision}` : 'No active session'}</span>
        <span>{session ? Object.entries(session.providers).map(([name, state]) => `${name} ${state}`).join(' · ') : `LiveKit · ${draft?.stt.provider === 'deepgram' ? 'Flux' : 'Ink-2'} · ${capabilities?.llm_backend === 'groq' ? 'Groq' : 'OpenRouter'} · Sonic`}</span>
        {session && <span>{session.metrics.completed} turns · {session.metrics.requests} requests · {session.metrics.interruptions} interruptions</span>}
      </footer>
    </main>
  </div>
}
