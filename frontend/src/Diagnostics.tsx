import { Activity, ArrowUpRight } from 'lucide-react'
import { useState } from 'react'
import { CartesianGrid, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { ms, timeline } from './measurements'
import type { Event, Snapshot } from './types'

type Network = { jitter?: number; rtt?: number; loss?: number; buffer?: number }

export function Diagnostics({ snapshot, events, network, playbackEstimate }: { snapshot?: Snapshot; events: Event[]; network: Network; playbackEstimate?: number }) {
  const [selection, setSelection] = useState('')
  const turns = snapshot?.metrics.turns ?? []
  const turn = turns.find(turn => turn.id === selection) ?? turns.at(-1)
  const layout = turn ? timeline(turn) : undefined
  const chart = turns.map((row, index) => ({
    turn: index + 1, revision: row.revision,
    publish: row.server_ms ?? undefined, confirmation: row.confirmed_to_publish_ms ?? undefined,
  }))
  const metrics = snapshot?.metrics
  const percentile = metrics?.server
  const eventOrigin = events[0]?.at_ms ?? 0
  const stt = turn?.stt_provider ?? snapshot?.configuration?.stt.provider
  return <aside className="panel diagnostics">
    <div className="panel-heading"><Activity size={17} /><h2>Live diagnostics</h2><span className="heading-extra">SERVER</span></div>
    <div className="kpis">
      <div className="kpi important"><span>Speech end → publish</span><strong>{ms(turn?.server_ms)}</strong><small>{stt === 'cartesia' ? 'Ink-2 has no word timings' : 'Estimated speech end'}</small></div>
      <div className="kpi"><span>Final EOT → publish</span><strong>{ms(turn?.confirmed_to_publish_ms)}</strong><small>Server clock</small></div>
      <div className="kpi"><span>Eager lead</span><strong>{ms(turn?.eager_lead_ms)}</strong><small>{metrics ? `${metrics.commits}/${metrics.attempts} committed` : 'Awaiting generation'}</small></div>
      <div className="kpi"><span>Cartesia TTFA</span><strong>{ms(turn?.tts_ms)}</strong><small>Submit → first PCM</small></div>
    </div>
    <section className="diagnostic-section">
      <div className="section-head"><h3>Execution timeline</h3>
        {turns.length > 0 && <select aria-label="Choose turn" value={turn?.id} onChange={event => setSelection(event.target.value)}>
          {turns.map((item, index) => <option key={item.id} value={item.id}>Turn {index + 1} · r{item.revision}</option>)}
        </select>}
      </div>
      {layout?.spans.length ? <>
        <div className="waterfall">
          {layout.spans.map((span, index) => <div className="waterfall-row" key={index}>
            <span>{span.label}</span>
            <div className="time-track"><div className={`span ${span.kind}`}
              title={`${Math.round(span.start - layout.origin)}–${Math.round(span.end - layout.origin)} ms`}
              style={{ left: `${(span.start - layout.origin) * 100 / layout.extent}%`,
                width: `${(span.end - span.start) * 100 / layout.extent}%` }} /></div>
          </div>)}
        </div>
        <div className="time-axis"><span>0 ms</span><span>{Math.round(layout.extent / 2)} ms</span><span>{Math.round(layout.extent)} ms</span></div>
      </> : <div className="chart-empty"><span>Turn timings appear after you speak.</span></div>}
      <div className="breakdown">
        <span>EOT <b>{ms(turn?.eot_ms)}</b></span><span>LLM first answer <b>{ms(turn?.llm_first_speakable_ms)}</b></span>
        <span>Aggregation <b>{ms(turn?.aggregation_ms)}</b></span><span>Acknowledgement <b>{ms(turn?.ack_ms)}</b></span>
        <span>Output stop <b>{ms(turn?.barge_in_ms)}</b></span>
        <span>LLM duration <b>{ms(turn?.llm_duration_ms)}</b></span>
        <span>LLM tokens <b>{turn?.tokens ?? 'N/A'}</b></span>
        <span>Tokens/sec <b>{turn?.tokens_per_second ?? 'N/A'}</b></span>
        <span>TTS real-time factor <b>{turn?.tts_real_time_factor?.toFixed(2) ?? 'N/A'}</b></span>
      </div>
    </section>
    <section className="diagnostic-section">
      <div className="section-head"><h3>Response latency</h3><span className="target"><i /> 500 ms target</span></div>
      <div className="history-chart">
        {chart.some(item => item.publish !== undefined || item.confirmation !== undefined) ?
          <ResponsiveContainer width="100%" height="100%">
            <LineChart data={chart} margin={{ top: 12, right: 12, left: -16, bottom: 0 }}>
              <CartesianGrid vertical={false} stroke="#e0e3ea" strokeDasharray="3 4" />
              <XAxis dataKey="turn" tickLine={false} axisLine={false} tick={{ fill: '#596478', fontSize: 10 }} />
              <YAxis tickLine={false} axisLine={false} tick={{ fill: '#596478', fontSize: 10 }} domain={[0, (max: number) => Math.max(600, max)]} />
              <Tooltip labelFormatter={label => `Turn ${label}`} formatter={value => ms(Number(value))} />
              <ReferenceLine y={500} stroke="#ad6c2e" strokeDasharray="5 4" />
              <Line type="linear" dataKey="publish" name="Speech end → publish" stroke="#254dcb" strokeWidth={2} dot={{ r: 3 }} isAnimationActive={false} />
              <Line type="linear" dataKey="confirmation" name="Final EOT → publish" stroke="#008372" strokeWidth={1.5} dot={{ r: 2 }} isAnimationActive={false} />
            </LineChart>
          </ResponsiveContainer> : <div className="chart-empty"><span>Completed responses will populate the chart.</span></div>}
      </div>
      <div className="breakdown">
        <span>P50 <b>{ms(percentile?.p50)}</b></span><span>P95 <b>{ms(percentile?.p95)}</b></span>
        <span>P99 <b>{ms(percentile?.p99)}</b></span><span>Samples <b>{percentile?.samples ?? 0}</b></span>
        <span>Below 500 ms <b>{percentile?.below_500_percent == null ? 'N/A' : `${percentile.below_500_percent}%`}</b></span>
        <span>Browser onset estimate <b>{ms(playbackEstimate)}</b></span>
      </div>
      {metrics && <div className="breakdown">
        <span>Baseline P50 <b>{ms(metrics.by_mode.baseline.p50)} · n={metrics.by_mode.baseline.samples}</b></span>
        <span>Eager P50 <b>{ms(metrics.by_mode.eager.p50)} · n={metrics.by_mode.eager.samples}</b></span>
        <span>Speculative hit rate <b>{metrics.hit_rate == null ? 'N/A' : `${(100 * metrics.hit_rate).toFixed(0)}%`}</b></span>
        <span>Withdrawn attempts <b>{metrics.additional_requests}</b></span>
      </div>}
    </section>
    <section className="diagnostic-section">
      <div className="section-head"><h3>WebRTC receiver</h3><ArrowUpRight size={14} /></div>
      <div className="breakdown">
        <span>RTT <b>{ms(network.rtt)}</b></span><span>Jitter <b>{ms(network.jitter)}</b></span>
        <span>Packet loss <b>{network.loss == null ? 'N/A' : `${network.loss.toFixed(1)}%`}</b></span>
        <span>Jitter buffer <b>{ms(network.buffer)}</b></span>
      </div>
    </section>
    <section className="diagnostic-section event-section">
      <div className="section-head"><h3>Event stream</h3><small>{events.length} retained</small></div>
      <div className="event-list" tabIndex={0} aria-label="Chronological events">
        {events.length ? events.map(event => <div key={event.seq} title={JSON.stringify(event.data)}>
          <time>{Math.max(0, event.at_ms - eventOrigin).toFixed(0)} ms</time><code>{event.type}</code><small>r{event.revision}</small>
        </div>) : <p>Waiting for a session.</p>}
      </div>
    </section>
  </aside>
}
