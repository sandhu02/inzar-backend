from app.core.config import Settings, normalize_database_url


def test_neon_url_is_converted_for_asyncpg() -> None:
    url, tls = normalize_database_url(
        "postgresql://user:pw@ep-x-pooler.eu-central-1.aws.neon.tech/neondb"
        "?channel_binding=require&sslmode=require"
    )
    assert url == "postgresql+asyncpg://user:pw@ep-x-pooler.eu-central-1.aws.neon.tech/neondb"
    assert tls is True


def test_postgres_scheme_and_other_params_are_kept() -> None:
    url, tls = normalize_database_url(
        "postgres://u:p@host:5432/db?sslmode=disable&application_name=x"
    )
    assert url == "postgresql+asyncpg://u:p@host:5432/db?application_name=x"
    assert tls is False


def test_asyncpg_url_is_unchanged() -> None:
    raw = "postgresql+asyncpg://postgres:postgres@localhost:5432/inzar"
    assert normalize_database_url(raw) == (raw, False)


def test_settings_read_unpooled_url_and_enable_ssl(monkeypatch) -> None:
    monkeypatch.delenv("DATABASE_URL_DIRECT", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@ep-a-pooler.neon.tech/db?sslmode=require")
    monkeypatch.setenv(
        "DATABASE_URL_UNPOOLED", "postgresql://u:p@ep-a.neon.tech/db?sslmode=require"
    )
    monkeypatch.setenv("DATABASE_SSL", "false")

    s = Settings(_env_file=None)

    assert s.DATABASE_URL == "postgresql+asyncpg://u:p@ep-a-pooler.neon.tech/db"
    assert s.DATABASE_URL_DIRECT == "postgresql+asyncpg://u:p@ep-a.neon.tech/db"
    assert s.DATABASE_SSL is True


def test_direct_url_wins_over_unpooled(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL_DIRECT", "postgresql+asyncpg://u:p@direct/db")
    monkeypatch.setenv("DATABASE_URL_UNPOOLED", "postgresql+asyncpg://u:p@unpooled/db")

    s = Settings(_env_file=None)

    assert s.DATABASE_URL_DIRECT == "postgresql+asyncpg://u:p@direct/db"
