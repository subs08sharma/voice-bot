import type { Event, Turn } from './types'

export function mergeEvents(previous: Event[], recent: Event[]): Event[] {
  const merged = new Map(previous.map(event => [event.seq, event]))
  for (const event of recent) merged.set(event.seq, event)
  return Array.from(merged.values()).sort((a, b) => a.seq - b.seq).slice(-240)
}

export const ms = (value: number | null | undefined) =>
  value == null || !Number.isFinite(value) ? 'N/A' : `${Math.round(value)} ms`

type Span = { label: string; start: number; end: number; kind: string }

export function timeline(turn: Turn): { origin: number; extent: number; spans: Span[] } {
  const spans: Span[] = []
  const add = (label: string, start: unknown, end: unknown, kind: string) => {
    if (typeof start === 'number' && Number.isFinite(start) &&
        typeof end === 'number' && Number.isFinite(end) && end >= start) {
      spans.push({ label, start, end, kind })
    }
  }
  const times = turn.times
  add(turn.stt_provider === 'cartesia' ? 'Ink-2 detection' : 'Flux detection', times['speech.end_estimated'], times['stt.end'], 'stt')
  for (const gen of Object.values(turn.generations)) {
    const start = gen['llm.started']
    const finish = gen['llm.completed'] ?? gen['speculation.cancelled'] ?? gen['llm.first_speakable']
    const backend = gen.backend === 'groq' ? 'Groq' : 'OpenRouter'
    add(gen.speculative ? gen['speculation.cancelled'] ? 'Eager · cancelled' : `Eager ${backend}` : backend, start, finish,
      gen.speculative ? 'eager' : 'llm')
    add('Cartesia', gen['tts.submitted'], gen['tts.audio'], 'tts')
  }
  if (typeof times['stt.end'] === 'number') add('Final EOT', times['stt.end'], times['stt.end'], 'marker')
  if (typeof times['output.published'] === 'number') add('Published', times['output.published'], times['output.published'], 'marker')
  const origin = spans.length ? Math.min(...spans.map(span => span.start)) : 0
  const extent = spans.length ? Math.max(1, Math.max(...spans.map(span => span.end)) - origin) : 1
  return { origin, extent, spans }
}
