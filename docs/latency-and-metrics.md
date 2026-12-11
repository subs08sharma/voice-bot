# Latency and metrics

Each server event carries a monotonic millisecond timestamp, sequence number, revision and relevant session, participant, turn and generation identities. The waterfall uses one server time axis. A provider word end is mapped to a recently submitted STT input frame to estimate speech end. Clock domains for WebRTC receiver and server events remain independent.

| Metric | Start and endpoint |
| --- | --- |
| Flux EOT estimate | Mapped end of last recognized word at STT input → Flux final EOT receipt |
| Eager lead | Speculative LLM request start → final EOT receipt, same turn |
| LLM TTFB | Request start → native first-byte callback |
| First speakable | Request start → first nonblank filtered answer text |
| LLM processing | Request start → completion for the same attempt |
| Aggregation | First post-gate answer text at TTS → first TTS call |
| Cartesia TTFA | First TTS call → first matching PCM frame received by the Cartesia adapter |
| Cartesia real-time factor | Synthesis interval from first submission to provider completion, divided by generated PCM duration |
| Server response | Mapped speech end → first substantive PCM accepted by LiveKit |
| Confirmed to publish | Flux final EOT receipt → first substantive PCM accepted by LiveKit |
| Acknowledgement | Estimated speech end → first cached acknowledgement PCM accepted by transport |
| Server output stop | New user speech-start detection → native bot-stopped frame when associated with the interrupted attempt |
| Harness response | Annotated end of fixture speech → first detected substantive PCM at pipeline output or LiveKit receiver |
| Browser receiver | Native selected/nominated-pair RTT and inbound audio jitter when exposed. Packet loss uses interval deltas. Jitter buffer is the accumulated delay delta divided by emitted-count delta. |
| Browser onset estimate | Last voiced microphone level sample → sustained decoded agent level onset. Both are sampled with the same browser AudioContext clock. The most recent estimate is displayed independently of the server’s turn IDs. This estimate is unavailable when cached acknowledgements are enabled. |

Usage frames carry LLM token usage when available. Actual inference requests, speculative attempts, commits, withdrawals, interruptions and completed turns have separate counters. The short provider route check is recorded separately as a setup event. Hit rate divides commits by attempts. P50/P95/P99 use the completed retained sample window with valid intervals, show sample counts, and use strict latency below 500 ms for the target rate. Unavailable data is presented as N/A. Finite and ordered endpoints are required for a latency.

Token rate uses reported completion tokens over native first byte to LLM completion. Cancelled streams may lack usage. Price estimates are unavailable without matching account rates. Exact physical audibility remains outside the browser and server measurements. Avoid adding overlapping provider spans or subtracting browser time from the server clock.
