from dataclasses import dataclass
from typing import Literal

from .config import SessionConfiguration

ParticipantIdentity = str


@dataclass(frozen=True, slots=True)
class Participant:
    id: ParticipantIdentity
    role: Literal["human", "agent"]
    name: str


@dataclass(frozen=True, slots=True)
class AgentDefinition:
    participant: Participant
    configuration: SessionConfiguration
    capabilities: tuple[str, ...] = ("speech",)


@dataclass(frozen=True, slots=True)
class ConversationRoom:
    id: str
    participants: tuple[Participant, ...]


@dataclass(frozen=True, slots=True)
class ConversationSession:
    id: str
    room: ConversationRoom
    agent: AgentDefinition


@dataclass(frozen=True, slots=True)
class GenerationIdentity:
    id: str
    turn_id: str
    revision: int


@dataclass(frozen=True, slots=True)
class ConversationTurn:
    id: str
    participant_id: str
    revision: int


class DirectConversationStrategy:
    def validate(self, room: ConversationRoom) -> None:
        if sorted(participant.role for participant in room.participants) != ["agent", "human"]:
            raise ValueError("A direct conversation requires one human and one agent")


class GroupConversationStrategy:
    def validate(self, room: ConversationRoom) -> None:
        raise ValueError("Group conversation is unavailable")
