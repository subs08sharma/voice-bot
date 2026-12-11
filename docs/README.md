# Voice Lab engineering documentation

Voice Lab is a real-time voice playground for experimenting with streaming recognition, early turn prediction, speculative language-model execution, and streaming speech synthesis. The application supports direct calls and group rooms with one agent and independent human microphone tracks. The engineering target is a first substantive response in under 500 ms, measured with a named latency boundary and a known sample count.

| Document | Contents |
| --- | --- |
| [Architecture](architecture.md) | System topology, provider stack, runtime ownership, and module map |
| [Conversation lifecycle and API](conversation-lifecycle.md) | Room states, media and access contracts, speculative execution, interruption, and configuration transitions |
| [Group conversations](group-conversations.md) | Per-participant recognition, speaker attribution, floor coordination, and group authorization |
| [Architecture decisions](decisions.md) | Design rationale, trade-offs, and alternatives |
| [Configuration](configuration.md) | Supported settings, presets, provider routing, and admission budgets |
| [Latency and observability](latency-and-metrics.md) | Measurement boundaries, event schema, counters, and waterfall interpretation |
| [Benchmarking](benchmarking.md) | Replay methods, verification commands, and a dated deployment sample |
| [Deployment and operations](deployment.md) | Build, release, access, capacity planning, and incident diagnosis |
| [Extensibility and scaling](extensibility.md) | Provider extension points and future multi-agent and distributed designs |
| [Limitations](limitations.md) | Boundaries of the current implementation and its measurements |

Use the [quick start](../README.md#quick-start) to run the app. The [implementation plan](../IMPLEMENTATION_PLAN.md) records the original design work.
