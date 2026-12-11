/** Observe browser audio levels on a local clock without recording or transmitting PCM. */
export function startAudioMonitor(onEstimate: (latency: number) => void) {
  if (!globalThis.AudioContext) return undefined
  const context = new AudioContext()
  void context.resume().catch(() => undefined)
  const silent = context.createGain()
  silent.gain.value = 0
  silent.connect(context.destination)

  type Tap = { source: MediaStreamAudioSourceNode; analyser: AnalyserNode; samples: Float32Array<ArrayBuffer> }
  let mic: Tap | undefined
  let remote: Tap | undefined
  let audible = () => false
  let micStart = 0
  let lastSpeech = 0
  let claimedSpeech = 0
  let remoteStart = 0
  let remoteSamples = 0
  let wasRemote = false

  const tap = (track: MediaStreamTrack) => {
    const source = context.createMediaStreamSource(new MediaStream([track]))
    const analyser = context.createAnalyser()
    analyser.fftSize = 1024
    source.connect(analyser)
    analyser.connect(silent)
    return { source, analyser, samples: new Float32Array(analyser.fftSize) }
  }

  function detach(input: Tap | undefined) {
    input?.source.disconnect()
    input?.analyser.disconnect()
  }

  function level(input: Tap | undefined) {
    if (!input) return 0
    input.analyser.getFloatTimeDomainData(input.samples)
    let energy = 0
    for (const sample of input.samples) energy += sample * sample
    return Math.sqrt(energy / input.samples.length)
  }

  const interval = window.setInterval(() => {
    if (context.state !== 'running') return
    const at = context.currentTime * 1000
    const speaking = level(mic) > 0.024
    if (speaking) {
      if (!micStart) micStart = at
      if (at - micStart >= 70) lastSpeech = at
    } else {
      micStart = 0
    }

    if (audible() && level(remote) > 0.010) {
      if (!remoteStart) remoteStart = at
      remoteSamples++
      if (!wasRemote && remoteSamples >= 2) {
        wasRemote = true
        const intervalMs = remoteStart - lastSpeech
        if (!speaking && lastSpeech > claimedSpeech && intervalMs >= 45 && intervalMs < 9000) {
          onEstimate(intervalMs)
          claimedSpeech = lastSpeech
        }
      }
    } else {
      if (remoteStart && at - remoteStart > 180) wasRemote = false
      remoteSamples = 0
      if (!wasRemote) remoteStart = 0
    }
  }, 20)

  return {
    setMicrophone(track?: MediaStreamTrack) {
      detach(mic)
      mic = track ? tap(track) : undefined
      micStart = 0
      lastSpeech = 0
      claimedSpeech = 0
    },
    setRemote(track?: MediaStreamTrack, playing = () => false) {
      detach(remote)
      remote = track ? tap(track) : undefined
      audible = playing
      remoteStart = 0
      remoteSamples = 0
      wasRemote = false
    },
    resume: () => context.resume(),
    close() {
      clearInterval(interval)
      detach(mic)
      detach(remote)
      silent.disconnect()
      void context.close().catch(() => undefined)
    },
  }
}
