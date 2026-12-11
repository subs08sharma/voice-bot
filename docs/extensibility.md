# Extensibility

A room is the allocation and scaling unit. The direct strategy admits one human and one agent. The group strategy admits a bounded set of humans and one agent. Group perception adapters preserve the identity of each microphone track. The coordinator operates on normalized participant events, while the generation adapter owns the provider and output pipeline. See [Group conversations](group-conversations.md) for the ownership and cancellation model.

To add a provider, compose a Pipecat adapter at the pipeline factory, expose the supported settings in capabilities, and publish lifecycle events with the existing turn, stream, and generation identities. Extend smoke tests to exercise confirmation, cancellation, and reconnection on the new provider.

A multi-agent extension would add explicit target selection and isolate each agent's generation and playback lifecycle. The room arbiter would grant a single output floor across eligible agents and coordinate handoffs. Agent speech and agent-to-agent messages would carry typed agent identities as input to room context. In a distributed deployment, a dispatcher would require ownership fencing, room-aware draining, recovery, provider-aware admission, and region-aware media routing.
