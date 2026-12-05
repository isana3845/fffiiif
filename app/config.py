from pydantic_settings import BaseSettings, SettingsConfigDict
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "Умный автозаказ"
    database_url: str = f"sqlite:///{(BASE_DIR / 'app.db').as_posix()}"
    app_timezone: str = "Asia/Vladivostok"  # internal only, not shown in UI

    # GigaChat
    gigachat_enabled: bool = False
    gigachat_credentials: str = ""
    gigachat_scope: str = "GIGACHAT_API_PERS"
    gigachat_model: str = "GigaChat-2"
    gigachat_timeout: int = 30
    gigachat_max_retries: int = 2
    gigachat_verify_ssl_certs: bool = True
    gigachat_ca_bundle_file: str = ""
    gigachat_allow_business_data: bool = False

    # Scheduler
    scheduler_enabled: bool = True
    send_check_interval_minutes: int = 5  # how often to check for pending sends

settings = Settings()
