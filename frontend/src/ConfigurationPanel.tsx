import { Download, RotateCcw, SlidersHorizontal } from 'lucide-react'
import type { ReactNode } from 'react'
import type { Capabilities, Configuration, DeepgramSTT, GroupConfiguration } from './types'
import { VoicePicker } from './VoicePicker'

export function ConfigurationPanel({ value, defaults, capabilities, update, live, apply, applying, group, readOnly }:
  { value: Configuration; defaults: Configuration; capabilities: Capabilities; update: (value: Configuration) => void;
    live: boolean; apply: () => void; applying: boolean; group: boolean; readOnly: boolean }) {
  const set = <K extends keyof Configuration>(key: K, next: Configuration[K]) => update({ ...value, [key]: next })
  type NumberKeys = { [K in keyof Configuration]: Configuration[K] extends number ? K : never }[keyof Configuration]
  type BooleanKeys = { [K in keyof Configuration]: Configuration[K] extends boolean ? K : never }[keyof Configuration]
  type StringKeys = { [K in keyof Configuration]: Configuration[K] extends string ? K : never }[keyof Configuration]

  const number = (label: string, key: NumberKeys, min: number, max: number, step = 1) =>
    <label className="number-row">{label}<input type="number" min={min} max={max} step={step}
      value={value[key]} onChange={e => set(key, Number(e.target.value))} /></label>
  const toggle = (label: string, key: BooleanKeys) =>
    <label className="toggle-row">{label}<input type="checkbox" role="switch" checked={value[key]}
      onChange={e => set(key, e.target.checked)} /></label>
  const select = (label: string, key: StringKeys, options: Record<string, string>) =>
    <label className="select-row">{label}<select value={value[key]} onChange={e => set(key, e.target.value)}>
      {Object.entries(options).map(([id, text]) => <option value={id} key={id}>{text}</option>)}
    </select></label>
  const options = (entries: string[]) => Object.fromEntries(entries.map(entry => [entry, entry]))
  const room = value.group
  const setRoom = <K extends keyof GroupConfiguration>(key: K, next: GroupConfiguration[K]) =>
    set('group', { ...room, [key]: next })
  const roomNumber = (label: string, key: 'floor_settling_ms' | 'response_intent_ms' | 'interruption_speech_ms',
    min: number, max: number) =>
    <label className="number-row">{label}<input type="number" min={min} max={max} step={1}
      value={room[key]} onChange={event => setRoom(key, Number(event.target.value))} /></label>
  const stt = value.stt
  const sttOptions = capabilities.stt_providers[stt.provider]
  const sttNumber = (label: string, current: number, change: (next: number) => void,
    min: number, max: number, step = 1) =>
    <label className="number-row">{label}<input type="number" min={min} max={max} step={step}
      value={current} onChange={event => change(Number(event.target.value))} /></label>
  const section = (title: string, children: ReactNode, open = false) =>
    <details open={open || undefined}><summary>{title}</summary><div className="config-fields">{children}</div></details>

  const exportConfig = () => {
    const url = URL.createObjectURL(new Blob([JSON.stringify(value, null, 2)], { type: 'application/json' }))
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = 'voice-configuration.json'
    anchor.click()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  }

  return <aside className="panel config">
    <div className="panel-heading"><SlidersHorizontal size={17} /><h2>Configuration</h2>
      {readOnly && <small className="heading-extra">HOST MANAGED</small>}</div>
    <fieldset className="config-content" disabled={readOnly}>
    {group && section('Room participation', <>
      <label className="select-row">Agent name<input className="field-input" maxLength={32}
        value={room.agent_name} onChange={event => setRoom('agent_name', event.target.value)} /></label>
      <label className="select-row">Agent aliases <small>One per line</small>
        <textarea key={room.agent_aliases.join('|')} rows={2} defaultValue={room.agent_aliases.join('\n')}
          onBlur={event => setRoom('agent_aliases', event.target.value.split('\n').map(name => name.trim()).filter(Boolean))} />
      </label>
      <label className="select-row">Response policy<select value={room.response_policy}
        onChange={event => setRoom('response_policy', event.target.value as GroupConfiguration['response_policy'])}>
        <option value="explicit">Explicit addressing</option><option value="contextual">Contextual addressing</option>
        <option value="open">Open participation</option>
      </select></label>
      <label className="toggle-row">Classify ambiguous questions<input type="checkbox" role="switch"
        checked={room.ambiguous_classifier_enabled} disabled={room.response_policy === 'explicit'}
        onChange={event => setRoom('ambiguous_classifier_enabled', event.target.checked)} /></label>
      {roomNumber('Floor settling (ms)', 'floor_settling_ms', 0, 1000)}
      {roomNumber('Response intent lifetime (ms)', 'response_intent_ms', 500, 15000)}
      <label className="select-row">Interruption policy<select value={room.interruption_policy}
        onChange={event => setRoom('interruption_policy', event.target.value as GroupConfiguration['interruption_policy'])}>
        <option value="sustained">Sustained speech</option><option value="directed">Agent-directed speech</option>
        <option value="disabled">Disabled</option>
      </select></label>
      {room.interruption_policy !== 'disabled' && roomNumber('Interruption speech (ms)', 'interruption_speech_ms', 150, 3000)}
      <label className="toggle-row">Group speculation<input type="checkbox" role="switch"
        checked={room.speculation_enabled} disabled={!value.eager_enabled}
        onChange={event => setRoom('speculation_enabled', event.target.checked)} /></label>
      <div className="setting-note">Up to {capabilities.max_group_participants} humans per room</div>
    </>, true)}
    <div className="preset-buttons" role="group" aria-label="Experiment presets">
      <button type="button" aria-pressed={!value.eager_enabled} onClick={() => set('eager_enabled', false)}>Baseline</button>
      <button type="button" aria-pressed={value.eager_enabled} onClick={() => set('eager_enabled', true)}>Eager</button>
      {Object.entries(sttOptions.presets).map(([name, preset]) => {
        const fields = new Map(Object.entries(stt))
        return <button type="button" key={name} aria-pressed={value.eager_enabled &&
          Object.entries(preset).every(([key, score]) => fields.get(key) === score)}
          onClick={() => update({ ...value, stt: { ...stt, ...preset }, eager_enabled: true })}>
          {name[0].toUpperCase() + name.slice(1)}
        </button>
      })}
    </div>
    {section('Turn detection', <>
      <label className="select-row">Speech-to-text provider<select value={stt.provider}
        onChange={event => {
          const next = capabilities.stt_providers[event.target.value as Configuration['stt']['provider']].defaults
          set('stt', next.provider === 'deepgram' && value.tts_language === 'hi'
            ? { ...next, model: 'flux-general-multi' } : next)
        }}>
        <option value="cartesia">Cartesia Ink-2</option>
        <option value="deepgram" disabled={capabilities.stt_providers.deepgram.missing.length > 0}>
          Deepgram Flux{capabilities.stt_providers.deepgram.missing.length > 0 ? ' · key required' : ''}
        </option>
      </select></label>
      {toggle('Eager execution', 'eager_enabled')}
      {stt.provider === 'cartesia' ? <>
        {sttNumber('Turn start threshold', stt.turn_start_threshold, next => set('stt', { ...stt, turn_start_threshold: next }), 0.5, 0.9, 0.01)}
        {sttNumber('Eager end threshold', stt.turn_eager_end_threshold, next => set('stt', { ...stt, turn_eager_end_threshold: next }), 0.3, 0.8, 0.01)}
        {sttNumber('Turn end threshold', stt.turn_end_threshold, next => set('stt', { ...stt, turn_end_threshold: next }), 0.05, 0.5, 0.01)}
        {sttNumber('No new text timeout (ms)', stt.turn_end_timeout_ms, next => set('stt', { ...stt, turn_end_timeout_ms: next }), 640, 11200)}
      </> : <>
        <label className="select-row">Flux model<select value={stt.model}
          onChange={event => set('stt', { ...stt, model: event.target.value as DeepgramSTT['model'] })}>
          <option value="flux-general-en" disabled={value.tts_language === 'hi'}>English</option>
          <option value="flux-general-multi">Multilingual</option>
        </select></label>
        {value.eager_enabled && sttNumber('Eager EOT confidence', stt.eager_eot_threshold, next => set('stt', { ...stt, eager_eot_threshold: next }), 0.3, 0.9, 0.01)}
        {sttNumber('Final EOT confidence', stt.eot_threshold, next => set('stt', { ...stt, eot_threshold: next }), 0.5, 0.99, 0.01)}
        {sttNumber('Silence timeout (ms)', stt.eot_timeout_ms, next => set('stt', { ...stt, eot_timeout_ms: next }), 500, 60000)}
      </>}
      {value.eager_enabled && number('Speculation timeout (ms)', 'speculation_timeout_ms', 500, 60000)}
      {toggle('Silero VAD', 'enable_silero_vad')}
      {value.enable_silero_vad && <>
        {number('Confidence', 'vad_confidence', 0.1, 1, 0.01)}
        {number('Speech start (s)', 'vad_start_secs', 0.05, 1, 0.01)}
        {number('Speech stop (s)', 'vad_stop_secs', 0.05, 2, 0.01)}
        {number('Minimum volume', 'vad_min_volume', 0, 1, 0.01)}
      </>}
    </>, true)}
    {section('Language model', <>
      <label className="select-row">{capabilities.llm_backend === 'openrouter' ? 'OpenRouter' : 'Groq'} model<select value={value.llm_model} onChange={event => {
        const model = event.target.value
        update({ ...value, llm_model: model, llm_reasoning_effort: capabilities.models[model][0] })
      }}>{Object.keys(capabilities.models).map(model => <option key={model}>{model}</option>)}</select></label>
      {select('Reasoning effort', 'llm_reasoning_effort', options(capabilities.models[value.llm_model] ?? []))}
      {capabilities.llm_backend === 'openrouter' && <>
        <label className="select-row">Upstream provider<select value={value.llm_upstream_provider ?? ''}
          onChange={event => update({ ...value, llm_upstream_provider: event.target.value || null,
            llm_routing_priority: event.target.value ? 'default' : value.llm_routing_priority })}>
          <option value="">Automatic</option>
          {capabilities.upstream_providers.map(provider => <option key={provider}>{provider}</option>)}
        </select></label>
        {!value.llm_upstream_provider && select('Routing priority', 'llm_routing_priority',
          { default: 'OpenRouter default', latency: 'Lowest latency', throughput: 'Highest throughput', price: 'Lowest price' })}
        {toggle('Allow provider fallback', 'llm_allow_fallbacks')}
      </>}
      {number('Temperature', 'llm_temperature', 0, 2, 0.05)}
      {number('Completion token cap', 'llm_max_completion_tokens', 64, 1024)}
      {number('History turns', 'history_turns', 1, 30)}
      <label className="select-row">System prompt<textarea maxLength={4000} rows={5}
        value={value.system_prompt} onChange={e => set('system_prompt', e.target.value)} /></label>
    </>)}
    {section('Speech synthesis', <>
      {select('Cartesia model', 'tts_model', options(['sonic-3.6', 'sonic-3.5']))}
      <VoicePicker voiceId={value.tts_voice_id} fallbackIds={capabilities.voices} language={value.tts_language}
        onVoice={next => set('tts_voice_id', next)}
        onLanguage={(language, voice) => update({
          ...value, tts_language: language, tts_voice_id: voice,
          enable_cached_acknowledgements: language === 'en' && value.enable_cached_acknowledgements,
          stt: language === 'hi' && stt.provider === 'deepgram'
            ? { ...stt, model: 'flux-general-multi' } : stt,
        })} />
      {number('Speed', 'tts_speed', 0.6, 1.5, 0.05)}
      <label className="select-row">Text aggregation<select value={value.tts_text_aggregation} onChange={event => {
        const mode = event.target.value
        update({ ...value, tts_text_aggregation: mode, tts_buffer_ms: mode === 'token' ? 180 : 0 })
      }}><option value="sentence">Sentence</option><option value="token">Token</option></select></label>
      {number('Provider buffer (ms)', 'tts_buffer_ms', value.tts_text_aggregation === 'token' ? 1 : 0, 5000)}
    </>)}
    {section('Conversation', <>
      {!group && toggle('Interruptions', 'enable_interruption')}
      {value.tts_language === 'en' && toggle('Cached acknowledgements', 'enable_cached_acknowledgements')}
      {value.enable_cached_acknowledgements && <>
        {number('Acknowledgement delay (ms)', 'acknowledgement_delay_ms', 200, 2500)}
        {capabilities.acknowledgements.map(phrase => <label className="toggle-row" key={phrase}>{phrase}
          <input type="checkbox" checked={value.acknowledgement_phrases.includes(phrase)} onChange={event => {
            set('acknowledgement_phrases', event.target.checked
              ? [...value.acknowledgement_phrases, phrase]
              : value.acknowledgement_phrases.filter(item => item !== phrase))
          }} /></label>)}
      </>}
    </>)}
    <div className="config-actions">
      <button className="ghost" onClick={() => update(defaults)}><RotateCcw size={13} /> Defaults</button>
      <button className="ghost" onClick={exportConfig}><Download size={13} /> Export</button>
      {live && <button className="primary apply" onClick={apply} disabled={applying}>Apply configuration</button>}
    </div>
    </fieldset>
  </aside>
}
