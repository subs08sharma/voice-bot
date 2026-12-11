import test from 'node:test'
import assert from 'node:assert/strict'
import { mergeEvents, ms, timeline } from './measurements.ts'
import type { Event, Turn } from './types.ts'

test('event replay deduplicates and sorts by server sequence', () => {
  const event = (seq: number) => ({ seq } as Event)
  assert.deepEqual(mergeEvents([event(3), event(1)], [event(3), event(2)]).map(e => e.seq), [1, 2, 3])
})

test('waterfall places speculative inference before final EOT and uses one origin', () => {
  const turn = {
    times: { 'speech.end_estimated': 100, 'flux.end': 300, 'output.published': 460 },
    generations: { generation: { speculative: true, 'llm.started': 190, 'llm.completed': 420,
      'tts.submitted': 350, 'tts.audio': 440 } },
  } as unknown as Turn
  const { spans, origin, extent } = timeline(turn)
  assert.equal(origin, 100)
  assert.equal(extent, 360)
  assert.equal(spans.find(span => span.kind === 'eager')?.start, 190)
  assert.equal(ms(null), 'N/A')
})
