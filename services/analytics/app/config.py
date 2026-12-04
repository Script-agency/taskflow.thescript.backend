from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    mysql_dsn: str = "mysql+aiomysql://root:secret@host.docker.internal:3306/crm"
    redis_url: str = "redis://cache:6379/0"
    php_api_url: str = "http://webserver:80"
    jwt_algorithm: str = "RS256"
    oauth2_public_key_path: str = "/app/keys/public.key"
    jwt_public_key: str = ""
    oauth2_client_id: str = "taskflow"
    log_level: str = "INFO"


settings = Settings()
