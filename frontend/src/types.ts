export type CartesiaSTT = {
  provider: 'cartesia'
  model: 'ink-2'
  turn_start_threshold: number
  turn_eager_end_threshold: number
  turn_end_threshold: number
  turn_end_timeout_ms: number
}

export type DeepgramSTT = {
  provider: 'deepgram'
  model: 'flux-general-en' | 'flux-general-multi'
  eager_eot_threshold: number
  eot_threshold: number
  eot_timeout_ms: number
}

type STTOption<T> = {
  defaults: T
  presets: Record<string, Omit<T, 'provider' | 'model'>>
  missing: string[]
  stream_limit: number
}

export type Configuration = {
  stt: CartesiaSTT | DeepgramSTT
  eager_enabled: boolean
  speculation_timeout_ms: number
  enable_silero_vad: boolean
  vad_confidence: number
  vad_start_secs: number
  vad_stop_secs: number
  vad_min_volume: number
  llm_model: string
  llm_upstream_provider: string | null
  llm_routing_priority: string
  llm_allow_fallbacks: boolean
  llm_reasoning_effort: string
  llm_temperature: number
  llm_max_completion_tokens: number
  system_prompt: string
  history_turns: number
  tts_model: string
  tts_voice_id: string
  tts_language: string
  tts_speed: number
  tts_text_aggregation: string
  tts_buffer_ms: number
  enable_interruption: boolean
  enable_cached_acknowledgements: boolean
  acknowledgement_delay_ms: number
  acknowledgement_phrases: string[]
}

export type Capabilities = {
  models: Record<string, string[]>
  llm_backend: 'openrouter' | 'groq'
  upstream_providers: string[]
  stt_providers: { cartesia: STTOption<CartesiaSTT>; deepgram: STTOption<DeepgramSTT> }
  room_limit: number
  voices: string[]
  acknowledgements: string[]
  missing: string[]
  metrics: boolean
  events: boolean
  stt_region: string
}

export type Connection = {
  session_id: string
  room: string
  capability: string
  url: string
  token: string
  human_id: string
  agent_id: string
}

export type Event = {
  version: 1
  seq: number
  session_id: string
  at_ms: number
  clock: string
  revision: number
  type: string
  turn_id: string | null
  generation_id: string | null
  participant_id: string | null
  data: Record<string, unknown>
}

export type Turn = {
  id: string
  revision: number
  times: Record<string, number>
  generations: Record<string, Record<string, unknown>>
  outcome?: string
  mode?: 'baseline' | 'eager'
  stt_provider?: Configuration['stt']['provider']
  speech_end_source?: string
  server_ms: number | null
  confirmed_to_publish_ms: number | null
  eot_ms: number | null
  llm_ttfb_ms: number | null
  llm_first_speakable_ms: number | null
  eager_lead_ms: number | null
  tts_ms: number | null
  aggregation_ms: number | null
  ack_ms: number | null
  barge_in_ms: number | null
  llm_duration_ms: number | null
  tts_real_time_factor: number | null
  tokens: number | null
  tokens_per_second: number | null
}

export type Distribution = {
  samples: number
  p50: number | null
  p95: number | null
  p99: number | null
  below_500_percent: number | null
}

export type Snapshot = {
  session_id: string
  room: string
  state: string
  agent_state: string
  providers: Record<string, string>
  human_connected: boolean
  revision: number
  effective_revision: number | null
  desired_revision: number
  configuration: Configuration | null
  desired_configuration: Configuration
  configuration_status: { state: string; revision: number; reason?: string }
  transcript: { speaker: 'human' | 'agent'; text: string; turn_id: string; interrupted?: boolean }[]
  partial: string
  metrics: {
    enabled: boolean
    turns: Turn[]
    completed: number
    attempts: number
    commits: number
    cancellations: number
    requests: number
    interruptions: number
    hit_rate: number | null
    usage_tokens: number
    additional_requests: number
    server: Distribution
    confirmed: Distribution
    by_mode: Record<'baseline' | 'eager', Distribution>
  }
  cursor: number
}
