import type { RemoteAudioTrack, Room as LiveKitRoom } from 'livekit-client'
import { startAudioMonitor } from './audioMonitor'
import { useCallback, useEffect, useRef, useState } from 'react'
import { request, sessionUrl } from './api'
import { mergeEvents } from './measurements'
import type { Configuration, Connection, Event, Snapshot } from './types'

type Network = { jitter?: number; rtt?: number; loss?: number; buffer?: number }
type JoinOptions = { mode: Connection['mode']; displayName: string; invite?: string }
const message = (error: unknown) => error instanceof Error ? error.message : 'The operation failed.'
const departureUrl = (current: Connection) => sessionUrl(current) + (current.mode === 'group' ? '/participant' : '')

export function useConversation() {
  const [connection, setConnection] = useState<Connection>()
  const [snapshot, setSnapshot] = useState<Snapshot>()
  const [events, setEvents] = useState<Event[]>([])
  const [mediaState, setMediaState] = useState<string>('disconnected')
  const [telemetry, setTelemetry] = useState('offline')
  const [active, setActive] = useState<string[]>([])
  const [muted, setMuted] = useState(false)
  const [needsAudio, setNeedsAudio] = useState(false)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [addressed, setAddressed] = useState(false)
  const [network, setNetwork] = useState<Network>({})
  const roomRef = useRef<LiveKitRoom | null>(null)
  const playbackMonitor = useRef<ReturnType<typeof startAudioMonitor>>(undefined)
  const fillerEnabled = useRef(false)
  const [playbackEstimate, setPlaybackEstimate] = useState<number>()
  const sessionRef = useRef<Connection | undefined>(undefined)
  const audioTrack = useRef<RemoteAudioTrack | null>(null)
  const audioContainer = useRef<HTMLDivElement>(null)
  const addressTimer = useRef<ReturnType<typeof setTimeout>>(undefined)

  const end = useCallback(async () => {
    const current = sessionRef.current
    sessionRef.current = undefined
    setConnection(undefined)
    const room = roomRef.current
    roomRef.current = null
    audioTrack.current = null
    playbackMonitor.current?.close()
    playbackMonitor.current = undefined
    setPlaybackEstimate(undefined)
    setActive([])
    setMediaState('disconnected')
    setMuted(false)
    setNeedsAudio(false)
    setNetwork({})
    clearTimeout(addressTimer.current)
    setAddressed(false)
    const closed = await Promise.allSettled([
      room?.disconnect(),
      current ? request(departureUrl(current), 'DELETE', undefined, current) : undefined,
    ])
    if (closed[1].status === 'rejected' && !String(closed[1].reason).includes('Session unavailable')) {
      setError(message(closed[1].reason))
    }
  }, [])

  const start = async (configuration: Configuration, deviceId: string, options: JoinOptions) => {
    if (busy || sessionRef.current) return
    if (!navigator.mediaDevices?.getUserMedia) {
      setError('Microphone capture requires HTTPS or localhost.')
      return
    }
    setBusy(true)
    setError('')
    setEvents([])
    setSnapshot(undefined)
    fillerEnabled.current = configuration.enable_cached_acknowledgements
    playbackMonitor.current = startAudioMonitor(latency => {
      if (!fillerEnabled.current) setPlaybackEstimate(latency)
    })
    const media = await import('livekit-client').catch(() => undefined)
    if (!media) {
      await end()
      setError('The LiveKit browser client could not load. Refresh and try again.')
      setBusy(false)
      return
    }
    const { Room, RoomEvent, Track } = media
    const room = new Room({ audioCaptureDefaults: { echoCancellation: true, noiseSuppression: true,
      autoGainControl: true, deviceId: deviceId || undefined } })
    roomRef.current = room
    room.on(RoomEvent.ConnectionStateChanged, state => {
      if (roomRef.current === room) setMediaState(state)
    })
    room.on(RoomEvent.ActiveSpeakersChanged, speakers => {
      if (roomRef.current === room) setActive(speakers.map(person => person.identity))
    })
    room.on(RoomEvent.AudioPlaybackStatusChanged, playing => {
      if (roomRef.current === room) setNeedsAudio(!playing)
    })
    room.on(RoomEvent.TrackSubscribed, (track, _publication, participant) => {
      const current = sessionRef.current
      if (roomRef.current !== room || track.kind !== Track.Kind.Audio || !current) return
      const isAgent = participant.identity === current.agent_id
      if (!isAgent && (current.mode !== 'group' || _publication.source !== Track.Source.Microphone)) return
      const element = track.attach()
      audioContainer.current?.append(element)
      if (isAgent) {
        audioTrack.current = track as RemoteAudioTrack
        playbackMonitor.current?.setRemote(track.mediaStreamTrack,
          () => !element.paused && !element.muted && !track.isMuted)
      }
    })
    room.on(RoomEvent.TrackUnsubscribed, track => {
      track.detach().forEach(element => element.remove())
      if (audioTrack.current === track) {
        audioTrack.current = null
        playbackMonitor.current?.setRemote()
      }
    })
    try {
      void room.startAudio().catch(() => setNeedsAudio(true))
      setMediaState('connecting')
      const session = options.invite
        ? await request<Connection>('/api/sessions/join', 'POST', { invite: options.invite, display_name: options.displayName })
        : await request<Connection>('/api/sessions', 'POST', {
          configuration, mode: options.mode, display_name: options.displayName || undefined,
        })
      sessionRef.current = session
      setConnection(session)
      await room.connect(session.url, session.token)
      const publication = await room.localParticipant.setMicrophoneEnabled(true)
      if (!publication) throw new Error('The microphone could not be published.')
      playbackMonitor.current?.setMicrophone(publication.audioTrack?.mediaStreamTrack)
      setMuted(publication.isMuted)
    } catch (cause) {
      await end()
      if (cause instanceof DOMException && cause.name === 'NotAllowedError') {
        setError('Allow microphone access in your browser settings, then join again.')
      } else {
        setError(message(cause))
      }
    } finally {
      setBusy(false)
    }
  }

  useEffect(() => {
    if (!connection) return
    const current = connection
    let closed = false
    let timer: ReturnType<typeof setTimeout> | undefined
    let socket: WebSocket | undefined
    let failures = 0
    function connect() {
      if (closed) return
      setTelemetry('connecting')
      const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
      socket = new WebSocket(`${protocol}//${location.host}${sessionUrl(current)}/events`)
      socket.onopen = () => socket?.send(JSON.stringify({ capability: current.capability }))
      socket.onmessage = (incoming: MessageEvent<string>) => {
        const data = JSON.parse(incoming.data) as { version: number; type: string; snapshot: Snapshot; events: Event[] }
        if (data.version !== 1 || data.type !== 'snapshot') return
        failures = 0
        setTelemetry('live')
        setSnapshot(data.snapshot)
        const nextFiller = (data.snapshot.configuration ?? data.snapshot.desired_configuration).enable_cached_acknowledgements
        if (nextFiller !== fillerEnabled.current) {
          fillerEnabled.current = nextFiller
          setPlaybackEstimate(undefined)
        }
        setEvents(previous => mergeEvents(previous, data.events.filter(event => event.session_id === current.session_id)))
        if (data.snapshot.state === 'closed' || data.snapshot.state === 'failed') {
          setError('The voice session ended. Start a new conversation to reconnect.')
          void end()
        }
      }
      socket.onclose = event => {
        if (closed) return
        setTelemetry('offline')
        if (event.code === 1008) {
          setError('The session expired. Start a new conversation.')
          void end()
          return
        }
        timer = setTimeout(connect, Math.min(5000, 500 * (2 ** failures++)))
      }
    }
    connect()
    return () => {
      closed = true
      clearTimeout(timer)
      socket?.close()
    }
  }, [connection, end])

  useEffect(() => {
    if (mediaState !== 'connected') return
    let last: { time: number; delay: number; emitted: number; received: number; lost: number; track: RemoteAudioTrack } | undefined
    let stopped = false
    const sample = async () => {
      const track = audioTrack.current
      if (!track) return
      const report = await track.getRTCStatsReport().catch(() => undefined)
      if (!report || stopped || track !== audioTrack.current) return
      const next: Network = {}
      for (const item of report.values()) {
        if (item.type === 'candidate-pair' && item.nominated && typeof item.currentRoundTripTime === 'number') next.rtt = item.currentRoundTripTime * 1000
        if (item.type !== 'inbound-rtp' || item.kind !== 'audio') continue
        if (typeof item.jitter === 'number') next.jitter = item.jitter * 1000
        const current = { track, time: item.timestamp, delay: item.jitterBufferDelay, emitted: item.jitterBufferEmittedCount,
          received: item.packetsReceived, lost: item.packetsLost }
        if (last?.track === track && current.time > last.time) {
          const count = current.emitted - last.emitted
          const delay = current.delay - last.delay
          if (count > 0 && delay >= 0) next.buffer = 1000 * delay / count
          const lost = current.lost - last.lost
          const packets = current.received - last.received + lost
          if (lost >= 0 && packets > 0) next.loss = 100 * lost / packets
        }
        last = current
      }
      setNetwork(next)
    }
    const interval = setInterval(() => { void sample() }, 1000)
    return () => { stopped = true; clearInterval(interval) }
  }, [mediaState])

  useEffect(() => {
    const onExit = () => {
      const current = sessionRef.current
      if (current) void fetch(departureUrl(current), { method: 'DELETE', keepalive: true,
        headers: { Authorization: `Bearer ${current.capability}` } }).catch(() => undefined)
      playbackMonitor.current?.close()
      void roomRef.current?.disconnect()
    }
    window.addEventListener('pagehide', onExit)
    return () => window.removeEventListener('pagehide', onExit)
  }, [])

  const setMicrophone = async () => {
    const room = roomRef.current
    if (!room) return
    try {
      await room.localParticipant.setMicrophoneEnabled(muted)
      setMuted(!muted)
    } catch (cause) { setError(message(cause)) }
  }

  const switchDevice = async (id: string) => {
    try {
      if (id) {
        const room = roomRef.current
        await room?.switchActiveDevice('audioinput', id)
        const microphone = room?.localParticipant.getTrackPublication('microphone' as import('livekit-client').Track.Source)
        playbackMonitor.current?.setMicrophone(microphone?.audioTrack?.mediaStreamTrack)
      }
    } catch (cause) { setError(message(cause)) }
  }

  const apply = async (configuration: Configuration) => {
    if (connection && snapshot) {
      await request(sessionUrl(connection) + '/config', 'PATCH',
        { expected_revision: snapshot.revision, configuration }, connection)
    }
  }

  const reset = async () => {
    if (connection && snapshot) {
      await request(sessionUrl(connection) + '/reset', 'POST',
        { expected_revision: snapshot.revision }, connection)
    }
  }

  const reconnect = async () => {
    const current = sessionRef.current
    const room = roomRef.current
    if (!current || !room || busy) return
    setBusy(true)
    setError('')
    try {
      const next = await request<Connection>(sessionUrl(current) + '/reconnect', 'POST', undefined, current)
      await room.connect(next.url, next.token)
      await room.localParticipant.setMicrophoneEnabled(!muted)
      const microphone = room.localParticipant.getTrackPublications().find(track => track.kind === 'audio')
      playbackMonitor.current?.setMicrophone(microphone?.audioTrack?.mediaStreamTrack)
    } catch (cause) {
      setError(message(cause))
    } finally {
      setBusy(false)
    }
  }

  const address = async () => {
    const current = sessionRef.current
    if (!current) return
    await request(sessionUrl(current) + '/address', 'POST', undefined, current)
    setAddressed(true)
    clearTimeout(addressTimer.current)
    addressTimer.current = setTimeout(() => setAddressed(false), 12000)
  }

  const terminate = async () => {
    const current = sessionRef.current
    if (!current) return
    await request(sessionUrl(current), 'DELETE', undefined, current)
    await end()
  }

  return { connection, snapshot, events, playbackEstimate, mediaState, telemetry, active, muted, needsAudio, error,
    busy, network, audioContainer, start, end, setMicrophone, switchDevice, apply, reset, reconnect,
    address, addressed, terminate,
    resumeAudio: () => {
      void playbackMonitor.current?.resume().catch(() => undefined)
      return roomRef.current?.startAudio().catch(cause => setError(message(cause)))
    },
    clearError: () => setError('') }
}
