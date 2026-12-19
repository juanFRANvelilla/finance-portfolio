import os
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine.url import make_url

# Ruta absoluta al directorio raíz del backend (independiente del cwd de PyCharm/uvicorn)
BACKEND_ROOT = Path(__file__).resolve().parents[2]

# APP_PROFILE selecciona el archivo .env a cargar:
#   (sin definir o "local")  →  .env           →  PostgreSQL en localhost
#   "server"                 →  .env.server    →  PostgreSQL en db.postgres.local:30432 (pre)
_profile = os.environ.get("APP_PROFILE", "local").strip().lower()
_env_file_name = ".env.server" if _profile == "server" else ".env"
ENV_FILE = BACKEND_ROOT / _env_file_name


class Settings(BaseSettings):
    """Configuracion de la aplicacion, cargada desde variables de entorno / .env."""

    database_url: str
    # En Docker Compose: host.docker.internal para llegar al Postgres del Mac
    database_host: str | None = None
    cors_origins: str = "http://localhost:4200"
    kucoin_api_key: str | None = None
    kucoin_secret: str | None = None
    kucoin_passphrase: str | None = None
    kraken_api_key: str | None = None
    kraken_secret: str | None = None
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    imap_user: str | None = None
    imap_password: str | None = None
    myinvestor_imap_mailbox_movements: str = "MyInvestor/Movimientos"
    myinvestor_imap_mailbox_transfers: str = "MyInvestor/Transferencias"
    myinvestor_entity_id: str = "myinvestor"
    kucoin_entity_id: str = "kucoin"
    kraken_entity_id: str = "kraken"
    trade_republic_entity_id: str = "trade_republic"

    model_config = SettingsConfigDict(env_file=str(ENV_FILE), extra="ignore")

    @property
    def cors_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def resolved_database_url(self) -> str:
        """DATABASE_URL, con el host sustituido si existe DATABASE_HOST."""
        url = make_url(self.database_url)
        if self.database_host:
            url = url.set(host=self.database_host)
        return url.render_as_string(hide_password=False)


@lru_cache
def get_settings() -> Settings:
    return Settings()
