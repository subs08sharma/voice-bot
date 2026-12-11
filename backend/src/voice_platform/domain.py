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
    mode: Literal["direct", "group"] = "direct"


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
    def __init__(self, maximum_humans: int = 4):
        self.maximum_humans = maximum_humans

    def validate(self, room: ConversationRoom) -> None:
        roles = [participant.role for participant in room.participants]
        if roles.count("agent") != 1 or not 1 <= roles.count("human") <= self.maximum_humans:
            raise ValueError(
                "A group conversation requires one agent and an admitted set of humans"
            )
        if len({participant.id for participant in room.participants}) != len(roles):
            raise ValueError("Participant identities must be unique")
