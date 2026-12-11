import { useEffect, useState } from 'react'
import { request } from './api'
import type { CatalogVoice, VoiceCatalog } from './types'

const locales = new Intl.DisplayNames(['en'], { type: 'language' })

export const replyLanguages = {
  en: 'English', es: 'Spanish', fr: 'French', de: 'German', pt: 'Portuguese',
  it: 'Italian', ja: 'Japanese', hi: 'Hindi',
}

const languageOf = (locale: string) => locale.split('-')[0]
const localeName = (locale: string) => {
  try { return locales.of(locale) ?? locale } catch { return locale }
}

export function VoicePicker({ voiceId, fallbackIds, language, onVoice, onLanguage }: {
  voiceId: string
  fallbackIds: string[]
  language: string
  onVoice: (voice: string) => void
  onLanguage: (language: string, voice: string) => void
}) {
  const [catalog, setCatalog] = useState<VoiceCatalog>()
  const [query, setQuery] = useState('')
  const [filter, setFilter] = useState<string | null>(null)
  const [failedPreview, setFailedPreview] = useState<string>()

  useEffect(() => {
    let active = true
    let timer: ReturnType<typeof setTimeout>
    const refresh = async () => {
      let delay = 30_000
      try {
        const result = await request<VoiceCatalog>('/api/config/voices')
        if (active) setCatalog(result)
        if (result.status === 'ready') delay = 900_000
      } catch {
        if (active) setCatalog(previous => ({
          status: previous?.voices.length ? 'stale' : 'unavailable',
          voices: previous?.voices ?? [],
        }))
      }
      if (active) timer = setTimeout(refresh, delay)
    }
    void refresh()
    return () => { active = false; clearTimeout(timer) }
  }, [])

  const fallback: CatalogVoice[] = fallbackIds.map((id, index) => ({
    id, name: index ? `Configured voice · ${id.slice(0, 8)}` : 'Default voice',
    locales: [], preview_url: null,
  }))
  const options = [...(catalog?.voices.length ? catalog.voices : fallback)]
    .sort((a, b) => a.name.localeCompare(b.name))
  const selected = options.find(voice => voice.id === voiceId)
  const scope = filter ?? language
  const accents = [...new Set(options.flatMap(voice => voice.locales))].sort()
  const keyword = query.trim().toLocaleLowerCase()
  const visible = options.filter(voice => {
    const matchesLocale = !scope || !voice.locales.length || voice.locales.some(locale =>
      scope.includes('-') ? locale === scope : languageOf(locale) === scope)
    const matchesQuery = !keyword || [voice.name, ...voice.locales, ...voice.locales.map(localeName)]
      .some(text => text.toLocaleLowerCase().includes(keyword))
    return matchesLocale && matchesQuery
  })

  return <>
    <label className="select-row">Reply language<select value={language} onChange={event => {
      const next = event.target.value
      const supports = (voice: CatalogVoice) => voice.locales.some(locale => languageOf(locale) === next)
      const nextVoice = selected && supports(selected) ? selected : options.find(supports)
      setFilter(null)
      setQuery('')
      onLanguage(next, nextVoice?.id ?? voiceId)
    }}>{Object.entries(replyLanguages).map(([code, label]) =>
      <option key={code} value={code}>{label}</option>)}</select></label>
    <label className="select-row">Search voices<input className="field-input" type="search" value={query}
      onChange={event => setQuery(event.target.value)} /></label>
    <label className="select-row">Voice language or accent<select value={scope}
      onChange={event => setFilter(event.target.value)}>
      <option value="">All voices</option>
      <optgroup label="Languages">{[...new Set([language, ...accents.map(languageOf)])].sort().map(code =>
        <option value={code} key={code}>{localeName(code)}</option>)}</optgroup>
      <optgroup label="Accents">{accents.filter(code => code.includes('-')).map(code =>
        <option value={code} key={code}>{localeName(code)}</option>)}</optgroup>
    </select></label>
    <label className="select-row">Voice<select value={voiceId} onChange={event => onVoice(event.target.value)}>
      {!voiceId && <option value="" disabled>Select a voice</option>}
      {voiceId && !visible.some(voice => voice.id === voiceId) &&
        <option value={voiceId}>{selected?.name ?? 'Current voice'}</option>}
      {visible.map(voice => <option key={voice.id} value={voice.id}>{voice.name}</option>)}
    </select></label>
    {selected?.preview_url && <audio className="voice-preview" key={selected.id} controls preload="none"
      aria-label={`Preview ${selected.name}`} src={selected.preview_url}
      onError={() => setFailedPreview(selected.id)} onCanPlay={() => setFailedPreview(undefined)} />}
    {failedPreview && selected?.id === failedPreview &&
      <div className="setting-note" role="status">Voice preview unavailable.</div>}
    {!catalog && <div className="setting-note" role="status">Loading Cartesia voices…</div>}
    {catalog?.status === 'unavailable' && <div className="setting-note" role="status">Cartesia catalog unavailable. Showing configured voices.</div>}
    {catalog?.status === 'stale' && <div className="setting-note" role="status">Showing the last available Cartesia catalog.</div>}
    {catalog?.status === 'ready' && visible.length === 0 && <div className="setting-note" role="status">No voices match these filters.</div>}
  </>
}
