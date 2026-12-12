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
        # Sarvam AI (TTS now, STT next)
    SARVAM_API_KEY: str = ""
    SARVAM_TTS_MODEL: str = "bulbul:v4-flash"

    # --- Voice: Sanchita ---
    # v4-flash speakers are lowercase persona IDs (name_lang_style); "Neha" or
    # any capitalized / v3-style name returns HTTP 400.
    # Sanchita is Sarvam's top-ranked female persona for Hindi customer/sales
    # calls and a top pick for English too. The language tag in the ID is not
    # a restriction, so the same voice speaks en-IN and hi-IN.
    SARVAM_TTS_SPEAKER: str = "sanchita_en_companion"      # en-IN replies
    SARVAM_TTS_SPEAKER_HI: str = "sanchita_en_companion"   # hi-IN replies

    # Language codes per reply language (tts.py picks via _voice_for(lang)).
    SARVAM_LANGUAGE: str = "en-IN"
    SARVAM_LANGUAGE_HI: str = "hi-IN"
    SARVAM_STT_MODEL: str = "saaras:v4"

    STT_KEYTERMS: str = "CloudDesk,Voxora,CRM,Aria,haan,nahi,theek hai,okay,excel,demo"
    STT_SILENCE_MS: int = 500
    STT_THRESHOLD: float = 0.65
    STT_MIN_SPEECH_MS: int = 400


settings = Settings()