import os
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parent.parent
ENVIRONMENT = os.getenv("ENVIRONMENT", "dev")


class Settings(BaseSettings):
    """
    Typed app configuration.

    Values come from `.env.dev` / `.env.prod` (picked by ENVIRONMENT, or QUYCA_CONFIG_FILE if set).
    Real environment variables take precedence over the file. See `.env.example`.
    """

    model_config = SettingsConfigDict(
        env_file=os.getenv("QUYCA_CONFIG_FILE") or ROOT_DIR / f".env.{ENVIRONMENT}",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    ENVIRONMENT: Literal["dev", "prod"] = "dev"

    APP_VERSION: str = "0.1.0"
    APP_DEBUG: bool = False
    APP_PORT: int = 8080

    API_URL_PREFIX: str = ""
    CORS_ORIGINS: list[str] = ["http://localhost:3000", r"https?://(.*\.)?impactu\.colav\.co$"]

    MONGO_SERVER: str
    MONGO_PORT: int = 27017
    MONGO_USERNAME: str = ""
    MONGO_PASSWORD: SecretStr = SecretStr("")
    MONGO_DATABASE: str
    MONGO_CALCULATIONS_DATABASE: str
    MONGO_IMPACTU_DATABASE: str

    # Topic curation tool (optional): without CLICKHOUSE_SERVER the /theme routes answer 503 and the rest of the API runs normally.
    CLICKHOUSE_SERVER: str = ""
    CLICKHOUSE_PORT: int = 8123
    CLICKHOUSE_USER: str = ""
    CLICKHOUSE_PASSWORD: SecretStr = SecretStr("")
    CLICKHOUSE_DB: str = ""
    # Database that holds the observatory tables (obs_bundle, obs_corte). Empty means the same as CLICKHOUSE_DB.
    OBSERVATORY_DB: str = ""

    # Table viewer (/datos, optional): read-only user of the relational mirror. Without KAHI_CH_HOST it answers 503.
    KAHI_CH_HOST: str = ""
    KAHI_CH_PORT: int = 8123
    KAHI_CH_USER: str = ""
    KAHI_CH_PASSWORD: SecretStr = SecretStr("")
    KAHI_CH_DB: str = "kahi"
    # Rows of a CSV download. Above DATOS_CSV_GRANDE_DESDE it is a large download that ClickHouse writes itself.
    DATOS_CSV_MAX_ROWS: int = 1_000_000
    DATOS_CSV_GRANDE_DESDE: int = 10_000
    # Without KAHI_CH_DESCARGAS_USER no download goes above 1,000,000 rows, whatever is set here (the limit of KAHI_CH_USER).
    # Related tables (child tables of a theme) and the size of any download, in bytes before compression (estimated).
    DATOS_CSV_MAX_ROWS_HIJAS: int = 1_000_000
    DATOS_CSV_MAX_BYTES: int = 300_000_000
    # Seconds a download or a query waits for a free slot (or for ClickHouse to take it) before answering busy.
    DATOS_COLA_ESPERA_S: int = 120
    # Downloads of one IP (waiting or running) and downloads in total (waiting or running) the queue accepts; above them
    # the answer is 429 at once, with Retry-After.
    DATOS_COLA_MAX_POR_IP: int = 6
    DATOS_COLA_MAX_TOTAL: int = 16
    # Parameters the viewer puts in its URL only for the interface (comma separated): the API ignores them, no 400, no cache key.
    DATOS_UI_PARAMS: str = "detalle"
    # Public address of the API (https://api.example.org) for the absolute URLs of /descargas; without it, the host of the request.
    DATOS_API_PUBLIC_URL: str = ""
    # Optional user for the large downloads (longer limits); without it they run as KAHI_CH_USER.
    KAHI_CH_DESCARGAS_USER: str = ""
    KAHI_CH_DESCARGAS_PASSWORD: SecretStr = SecretStr("")
    # IPs or networks (comma separated) of the servers whose X-Forwarded-For names the visitor, e.g. the web server.
    DATOS_CONSULTAS_POR_MINUTO: int = 120  # per visitor, requests that reach ClickHouse (cached ones do not count)
    DATOS_SUGERIR_POR_MINUTO: int = 600  # per visitor, /sugerir apart from the general quota
    TRUSTED_PROXIES: str = ""

    # Embeddings of the seed (optional): without them only the candidate routes answer 503.
    OLLAMA_URL: str = ""
    OLLAMA_MODEL: str = ""
    # Layers of the embedding model on the GPU, sent in every call. Empty lets Ollama decide; a lower value leaves
    # GPU memory for the reranker when both run on a small GPU.
    OLLAMA_NUM_GPU: int | None = None

    # Reranker of the second phase of the candidate list, a separate service next to Ollama. Empty URL turns it off.
    RERANKER_URL: str = ""
    RERANKER_TIMEOUT_S: int = 60

    ES_SERVER: str
    ES_USERNAME: str
    ES_PASSWORD: SecretStr
    ES_PERSON_COMPLETER_INDEX: str
    ES_INSTITUTION_COMPLETER_INDEX: str
    ES_GROUP_COMPLETER_INDEX: str
    ES_DEPARTMENT_COMPLETER_INDEX: str
    ES_FACULTY_COMPLETER_INDEX: str
    ES_SOURCES_COMPLETER_INDEX: str

    JWT_SECRET_KEY: SecretStr
    JWT_ACCESS_TOKEN_EXPIRES: int = 3600
    # Empty value means a host-only cookie (needed when the front runs on localhost).
    JWT_COOKIE_DOMAIN: str = ".impactu.colav.co"

    SENTRY_DSN: str = ""
    SENTRY_TRACES_SAMPLE_RATE: float = 1.0
    SENTRY_PROFILES_SAMPLE_RATE: float = 1.0

    LOCAL_STORAGE_PATH: str
    GOOGLE_CREDENTIALS: str
    GOOGLE_PARENT_ID: str

    GUNICORN_WORKERS: int = 12
    GUNICORN_TIMEOUT: int = 600


# Required fields are filled from the .env file at runtime, which type checkers cannot see.
settings: Settings = Settings()  # type: ignore[call-arg]
