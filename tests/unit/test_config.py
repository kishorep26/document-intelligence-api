from __future__ import annotations

import pytest
from pydantic import ValidationError

from docai.core.config import Settings, normalize_database_url


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "postgres://u:p@ep-x-pooler.neon.tech/neondb?sslmode=require&channel_binding=require",
            "postgresql+asyncpg://u:p@ep-x-pooler.neon.tech/neondb?ssl=require",
        ),
        ("postgresql://u@h:5432/db", "postgresql+asyncpg://u@h:5432/db"),
        ("postgresql+asyncpg://u@h/db", "postgresql+asyncpg://u@h/db"),
    ],
)
def test_database_url_normalisation(raw: str, expected: str) -> None:
    assert normalize_database_url(raw) == expected


def test_neon_env_names_are_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DOCAI_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgres://u@h/db?sslmode=require")
    assert Settings(_env_file=None).database_url == "postgresql+asyncpg://u@h/db?ssl=require"  # type: ignore[call-arg]


def test_bootstrap_key_refused_in_prod() -> None:
    with pytest.raises(ValidationError, match="BOOTSTRAP"):
        Settings(env="prod", bootstrap_api_key="dai_x_y")
    Settings(env="prod", demo_api_key="dai_demo_z")  # the restricted demo key is allowed
