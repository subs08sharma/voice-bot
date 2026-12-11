from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

ENV_FILES = ("../.env", ".env")
FLUX_HOSTS = {
    "global": "api.deepgram.com",
    "us": "api.us.deepgram.com",
    "eu": "api.eu.deepgram.com",
    "au": "api.au.deepgram.com",
    "in": "api.in.deepgram.com",
}
MODELS = {
    "openai/gpt-oss-20b": ("low", "medium", "high"),
    "openai/gpt-oss-120b": ("low", "medium", "high"),
    "qwen/qwen3.8-27b": ("none", "default", "low", "medium", "high"),
}
DEEPGRAM_TURN_PRESETS = {
    "conservative": {"eager_eot_threshold": 0.5, "eot_threshold": 0.85, "eot_timeout_ms": 2000},
    "balanced": {"eager_eot_threshold": 0.4, "eot_threshold": 0.7, "eot_timeout_ms": 1000},
    "aggressive": {"eager_eot_threshold": 0.3, "eot_threshold": 0.6, "eot_timeout_ms": 500},
}
CARTESIA_TURN_PRESETS = {
    "responsive": {
        "turn_start_threshold": 0.7,
        "turn_eager_end_threshold": 0.6,
        "turn_end_threshold": 0.4,
        "turn_end_timeout_ms": 4500,
    },
    "balanced": {
        "turn_start_threshold": 0.8,
        "turn_eager_end_threshold": 0.6,
        "turn_end_threshold": 0.3,
        "turn_end_timeout_ms": 5600,
    },
    "patient": {
        "turn_start_threshold": 0.8,
        "turn_eager_end_threshold": 0.3,
        "turn_end_threshold": 0.1,
        "turn_end_timeout_ms": 8000,
    },
}
STTProvider = Literal["cartesia", "deepgram"]
TURN_PRESETS = {"cartesia": CARTESIA_TURN_PRESETS, "deepgram": DEEPGRAM_TURN_PRESETS}
LEGACY_FLUX_FIELDS = {
    "stt_model": "model",
    "eager_eot_threshold": "eager_eot_threshold",
    "eot_threshold": "eot_threshold",
    "eot_timeout_ms": "eot_timeout_ms",
}
ProviderSlug = Annotated[
    str, StringConstraints(max_length=80, pattern=r"^[a-z0-9-]+(?:/[a-z0-9-]+)*$")
]
PHRASES = ("Let me think.", "One moment.", "Okay.", "Let me check.")
DEFAULT_CARTESIA_VOICE = "db6b0ed5-d5d3-463d-ae85-518a07d3c2b4"
REPLY_LANGUAGES = {
    "en": "English",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "pt": "Portuguese",
    "it": "Italian",
    "ja": "Japanese",
    "hi": "Hindi",
}
PROMPT = (
    "You are a helpful, natural conversational voice assistant. Respond directly and concisely "
    "using language suitable for spoken conversation. Prefer short sentences. Avoid markdown, "
    "unnecessary lists, lengthy introductions and repetitive acknowledgements. Maintain "
    "conversational context and adapt naturally when the user corrects or interrupts you."
)


class CartesiaSTTConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    provider: Literal["cartesia"] = "cartesia"
    model: Literal["ink-2"] = "ink-2"
    turn_start_threshold: float = Field(
        CARTESIA_TURN_PRESETS["balanced"]["turn_start_threshold"], ge=0.5, le=0.9
    )
    turn_eager_end_threshold: float = Field(
        CARTESIA_TURN_PRESETS["balanced"]["turn_eager_end_threshold"], ge=0.3, le=0.8
    )
    turn_end_threshold: float = Field(
        CARTESIA_TURN_PRESETS["balanced"]["turn_end_threshold"], ge=0.05, le=0.5
    )
    turn_end_timeout_ms: int = Field(
        CARTESIA_TURN_PRESETS["balanced"]["turn_end_timeout_ms"], ge=640, le=11200
    )

    @model_validator(mode="after")
    def threshold_order(self):
        if not self.turn_start_threshold > self.turn_eager_end_threshold > self.turn_end_threshold:
            raise ValueError("Cartesia thresholds must satisfy start > eager end > end")
        return self


class DeepgramSTTConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    provider: Literal["deepgram"] = "deepgram"
    model: Literal["flux-general-en", "flux-general-multi"] = "flux-general-en"
    eager_eot_threshold: float = Field(
        DEEPGRAM_TURN_PRESETS["balanced"]["eager_eot_threshold"], ge=0.3, le=0.9
    )
    eot_threshold: float = Field(
        DEEPGRAM_TURN_PRESETS["balanced"]["eot_threshold"], ge=0.5, le=0.99
    )
    eot_timeout_ms: int = Field(
        DEEPGRAM_TURN_PRESETS["balanced"]["eot_timeout_ms"], ge=500, le=60000
    )

    @model_validator(mode="after")
    def threshold_order(self):
        if self.eager_eot_threshold > self.eot_threshold:
            raise ValueError("Eager threshold must be at or below final threshold")
        return self


STTConfiguration = Annotated[
    CartesiaSTTConfiguration | DeepgramSTTConfiguration, Field(discriminator="provider")
]


def default_stt(provider: STTProvider) -> STTConfiguration:
    return DeepgramSTTConfiguration() if provider == "deepgram" else CartesiaSTTConfiguration()


class GroupConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    agent_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)
    ] = "Alex"
    agent_aliases: tuple[
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)], ...
    ] = Field(("assistant",), max_length=8)
    response_policy: Literal["explicit", "contextual", "open"] = "contextual"
    ambiguous_classifier_enabled: bool = False
    floor_settling_ms: int = Field(100, ge=0, le=1000)
    response_intent_ms: int = Field(4000, ge=500, le=15000)
    interruption_policy: Literal["sustained", "directed", "disabled"] = "sustained"
    interruption_speech_ms: int = Field(450, ge=150, le=3000)
    speculation_enabled: bool = True
    speculation_invalidation: Literal["conservative"] = "conservative"


class SessionConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    stt: STTConfiguration = Field(default_factory=CartesiaSTTConfiguration)
    eager_enabled: bool = True
    speculation_timeout_ms: int = Field(5000, ge=500, le=60000)
    enable_silero_vad: bool = False
    vad_confidence: float = Field(0.7, ge=0.1, le=1)
    vad_start_secs: float = Field(0.2, ge=0.05, le=1)
    vad_stop_secs: float = Field(0.2, ge=0.05, le=2)
    vad_min_volume: float = Field(0.6, ge=0, le=1)
    llm_model: Literal["openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b"] = (
        "openai/gpt-oss-20b"
    )
    llm_reasoning_effort: Literal["none", "default", "low", "medium", "high"] = "low"
    llm_upstream_provider: ProviderSlug | None = None
    llm_routing_priority: Literal["default", "latency", "throughput", "price"] = "default"
    llm_allow_fallbacks: bool = True
    llm_temperature: float = Field(0.4, ge=0, le=2)
    llm_max_completion_tokens: int = Field(512, ge=64, le=1024)
    system_prompt: str = Field(PROMPT, min_length=1, max_length=4000)
    history_turns: int = Field(12, ge=1, le=30)
    tts_model: Literal["sonic-3.6", "sonic-3.5"] = "sonic-3.6"
    tts_voice_id: str = Field("", max_length=64)
    tts_language: Literal["en", "es", "fr", "de", "pt", "it", "ja", "hi"] = "en"
    tts_speed: float = Field(1.0, ge=0.6, le=1.5)
    tts_text_aggregation: Literal["sentence", "token"] = "sentence"
    tts_buffer_ms: int = Field(0, ge=0, le=5000)
    enable_interruption: bool = True
    enable_cached_acknowledgements: bool = False
    acknowledgement_delay_ms: int = Field(600, ge=200, le=2500)
    acknowledgement_phrases: tuple[str, ...] = Field(PHRASES, min_length=1, max_length=4)
    group: GroupConfiguration = Field(default_factory=GroupConfiguration)

    def reply_instruction(self) -> str:
        instruction = f"Reply in {REPLY_LANGUAGES[self.tts_language]}."
        if self.tts_language == "hi":
            instruction += " Use Devanagari for Hindi and preserve proper names where appropriate."
        return f"{self.system_prompt}\n\n{instruction}"

    @model_validator(mode="before")
    @classmethod
    def migrate_flux_exports(cls, data):
        if (
            not isinstance(data, dict)
            or "stt" in data
            or not (LEGACY_FLUX_FIELDS.keys() & data.keys())
        ):
            return data
        mapped = dict(data)
        mapped["stt"] = {
            "provider": "deepgram",
            **{new: mapped.pop(old) for old, new in LEGACY_FLUX_FIELDS.items() if old in mapped},
        }
        return mapped

    @model_validator(mode="after")
    def combinations(self):
        if self.llm_reasoning_effort not in MODELS[self.llm_model]:
            raise ValueError("Selected model does not support this reasoning effort")
        if self.tts_text_aggregation == "token" and self.tts_buffer_ms == 0:
            raise ValueError("Token aggregation requires a positive Cartesia managed buffer")
        if any(phrase not in PHRASES for phrase in self.acknowledgement_phrases):
            raise ValueError("Choose acknowledgements from the approved phrases")
        if len(set(self.acknowledgement_phrases)) != len(self.acknowledgement_phrases):
            raise ValueError("Acknowledgement phrases must be unique")
        if self.enable_cached_acknowledgements and self.tts_language != "en":
            raise ValueError("Cached acknowledgement phrases are available in English")
        if (
            self.tts_language == "hi"
            and isinstance(self.stt, DeepgramSTTConfiguration)
            and self.stt.model == "flux-general-en"
        ):
            raise ValueError("For Hindi speech use Cartesia Ink-2 or Flux Multilingual")
        return self


class SessionDefaults(SessionConfiguration, BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILES, env_nested_delimiter="__", extra="ignore", frozen=True
    )
    tts_voice_id: str = Field(DEFAULT_CARTESIA_VOICE, max_length=64)

    @field_validator("tts_voice_id", mode="before")
    @classmethod
    def blank_voice_uses_default(cls, value):
        return value or DEFAULT_CARTESIA_VOICE


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ENV_FILES, extra="ignore", frozen=True)

    app_host: str = "0.0.0.0"
    app_port: int = 8000
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    livekit_url: str = ""
    livekit_api_key: SecretStr = SecretStr("")
    livekit_api_secret: SecretStr = SecretStr("")
    deepgram_api_key: SecretStr = SecretStr("")
    llm_backend: Literal["openrouter", "groq"] = "openrouter"
    openrouter_api_key: SecretStr = SecretStr("")
    groq_api_key: SecretStr = SecretStr("")
    cartesia_api_key: SecretStr = SecretStr("")
    stt_region: Literal["global", "us", "eu", "au", "in"] = "global"
    stt_sample_rate: int = Field(16000, ge=16000, le=16000)
    tts_sample_rate: int = Field(24000, ge=24000, le=24000)
    max_concurrent_sessions: int = Field(5, ge=1, le=20)
    max_group_participants: int = Field(4, ge=2, le=16)
    max_concurrent_humans: int = Field(12, ge=1, le=100)
    cartesia_stt_concurrency: int = Field(8, ge=1)
    cartesia_tts_concurrency: int = Field(2, ge=1)
    deepgram_stt_concurrency: int = Field(5, ge=1)
    max_session_duration_seconds: int = Field(900, ge=30, le=3600)
    session_idle_timeout_seconds: int = Field(120, ge=10, le=900)
    session_join_timeout_seconds: int = Field(30, ge=5, le=120)
    reconnect_grace_seconds: int = Field(20, ge=3, le=120)
    session_creations_per_minute_per_ip: int = Field(5, ge=1, le=60)
    session_creations_per_minute: int = Field(20, ge=1, le=200)
    group_joins_per_minute_per_ip: int = Field(20, ge=1, le=200)
    group_joins_per_minute: int = Field(80, ge=1, le=800)
    provider_timeout_seconds: int = Field(15, ge=3, le=60)
    enable_metrics: bool = True
    enable_event_stream: bool = True
    public_origin: str = ""
    tts_voice_ids: tuple[str, ...] = ()
    llm_models: tuple[str, ...] = ("openai/gpt-oss-20b", "openai/gpt-oss-120b")
    openrouter_providers: tuple[ProviderSlug, ...] = ("groq", "deepinfra/bf16", "coreweave/fp4")
    frontend_dist: Path = Path("../frontend/dist")

    @model_validator(mode="after")
    def provider_constraints(self):
        if self.livekit_url and not self.livekit_url.startswith(("wss://", "ws://")):
            raise ValueError("LIVEKIT_URL must be a WebSocket URL")
        if not self.llm_models or set(self.llm_models) - MODELS.keys():
            raise ValueError("LLM_MODELS must use supported model IDs")
        if self.llm_backend == "openrouter" and not self.openrouter_providers:
            raise ValueError("OPENROUTER_PROVIDERS must include at least one upstream route")
        return self

    def validate_llm(self, config: SessionConfiguration) -> None:
        if config.llm_model not in self.llm_models:
            raise ValueError("This LLM model is not enabled for the deployment")
        if self.llm_backend == "groq":
            if (
                config.llm_upstream_provider
                or config.llm_routing_priority != "default"
                or not config.llm_allow_fallbacks
            ):
                raise ValueError("OpenRouter routing settings require the OpenRouter backend")
        elif (
            config.llm_upstream_provider
            and config.llm_upstream_provider not in self.openrouter_providers
        ):
            raise ValueError("Choose an enabled OpenRouter upstream provider")

    @property
    def room_limit(self) -> int:
        return min(self.max_concurrent_sessions, self.cartesia_tts_concurrency)

    def stt_limit(self, provider: STTProvider) -> int:
        return (
            self.deepgram_stt_concurrency
            if provider == "deepgram"
            else self.cartesia_stt_concurrency
        )

    def missing_stt(self, provider: STTProvider) -> list[str]:
        if provider == "deepgram":
            return [] if self.deepgram_api_key.get_secret_value() else ["DEEPGRAM_API_KEY"]
        return [] if self.cartesia_api_key.get_secret_value() else ["CARTESIA_API_KEY"]

    def missing_shared(self, defaults: SessionConfiguration) -> list[str]:
        required = {
            "LIVEKIT_URL": self.livekit_url,
            "LIVEKIT_API_KEY": self.livekit_api_key.get_secret_value(),
            "LIVEKIT_API_SECRET": self.livekit_api_secret.get_secret_value(),
            **(
                {"OPENROUTER_API_KEY": self.openrouter_api_key.get_secret_value()}
                if self.llm_backend == "openrouter"
                else {"GROQ_API_KEY": self.groq_api_key.get_secret_value()}
            ),
            "CARTESIA_API_KEY": self.cartesia_api_key.get_secret_value(),
            "TTS_VOICE_ID": defaults.tts_voice_id,
        }
        return [name for name, value in required.items() if not value]

    def missing(self, defaults: SessionConfiguration) -> list[str]:
        return list(
            dict.fromkeys(
                [*self.missing_shared(defaults), *self.missing_stt(defaults.stt.provider)]
            )
        )

    def voices(self, defaults: SessionConfiguration) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(voice for voice in (defaults.tts_voice_id, *self.tts_voice_ids) if voice)
        )
