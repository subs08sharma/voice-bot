# Extensibility

A room is the allocation and scaling unit. The direct policy admits one human and one agent. The room domain stores a participant collection and the LiveKit transport preserves track identity. Group mode is explicitly unavailable.

To add a provider, compose a Pipecat adapter at the pipeline factory, expose the supported config in capabilities and publish the stage’s lifecycle events using existing turn and generation identities. Keep provider-specific fields and failure mapping at the adapter boundary. Extend smoke tests with exactly the same confirmation and cancellation handoffs.

Future group processing would keep an STT stream per input track, produce speaker-tagged turns for shared context, arbitrate conversational floor and output, and route committed turns to eligible agents. Speculation would validate speaker, addressee, context revision, floor ownership and target agent. Autonomous agents would submit typed messages to a room arbiter instead of feeding their speech into a human STT stream.

A future dispatcher assigns one authoritative worker per room. The worker keeps active buffers, provider streams, generation coordination and turn context locally. Distributed routing must define leases, ownership fencing, recovery when a worker dies, admission by both host and provider quota, room-aware draining, and regional placement. A routing registry, durable history, and optional recordings can be added independently after room ownership is reliable.
