# backend/app/config.py
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    GROQ_API_KEY: str = ""
    GROQ_MODEL: str = "openai/gpt-oss-120b"
    GROQ_REPLY_MODEL: str = "openai/gpt-oss-20b"
    DATABASE_URL: str = "postgresql://postgres:postgres123@localhost:5432/voxora"
    RECORDINGS_DIR: str = "recordings"
    PRODUCT_NAME: str = "CloudDesk CRM"

    # Email (MCP server reads the same .env directly; listed here so the
    # rest of the app can check they exist without importing os everywhere)
    SENDER_EMAIL: str = ""
    GMAIL_APP_PASSWORD: str = ""
    MEETING_LINK: str = ""
    DEMO_LINK: str = ""
    CHECKPOINT_DB_URL: str = ""   # optional; MemorySaver when empty
    AGENTS_API_KEY: str = ""   # if set, follow-up endpoints require X-API-Key header
    ALLOWED_EMAILS: str = ""

    # Sarvam AI (TTS now, STT next)
    SARVAM_API_KEY: str = ""
    SARVAM_TTS_MODEL: str = "bulbul:v4-flash"

    # --- Voice: Neha ---
    # Neha is a multilingual Bulbul voice: she speaks BOTH en-IN and hi-IN, so
    # English and Hinglish replies come out of the same voice (same "person").
    # She is used for every reply regardless of lang; SARVAM_TTS_SPEAKER_HI only
    # exists as an escape hatch if you ever want a different Hindi voice.
    SARVAM_TTS_SPEAKER: str = "Neha"                    # en-IN voice
    SARVAM_TTS_SPEAKER_HI: str = "Neha"                 # hi-IN voice (same multilingual speaker)

    # Language codes per reply language (tts.py picks via _voice_for(lang)).
    # SARVAM_LANGUAGE is the STT/default code; per-reply lang never reads it.
    SARVAM_LANGUAGE: str = "en-IN"
    SARVAM_LANGUAGE_HI: str = "hi-IN"
    SARVAM_STT_MODEL: str = "saaras:v4"

    STT_KEYTERMS: str = "CloudDesk,Voxora,CRM,Aria,haan,nahi,theek hai,okay,excel,demo"
    STT_SILENCE_MS: int = 500
    STT_THRESHOLD: float = 0.65
    STT_MIN_SPEECH_MS: int = 400


settings = Settings()