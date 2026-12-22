"""Fixtures compartidas. Ningún test usa API keys, red ni Redis real."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from backend.core.config import PROJECT_ROOT, Settings

FIXTURES_DIR = Path(__file__).parent / "fixtures"

# tiktoken descarga su vocabulario (cl100k_base) de internet la primera vez que se usa y lo
# guarda en una caché. En una máquina limpia y sin red, los tests de chunking fallaban por eso.
# El archivo viaja con los tests (es el oficial: tiktoken verifica su SHA-256 al cargarlo), así
# la suite no depende de la red ni de lo que haya en la caché de cada máquina. Se fija acá, al
# importar conftest, antes de que cualquier test pida un encoding.
os.environ["TIKTOKEN_CACHE_DIR"] = str(FIXTURES_DIR / "tiktoken")
COMPANY_PROFILE = PROJECT_ROOT / "data" / "company" / "perfil_empresa.json"


@pytest.fixture(autouse=True)
def _aislar_entorno(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Quita del entorno cualquier variable que Settings leería (p. ej. una key real exportada
    en la terminal). Así el resultado de un test no depende de la máquina donde corre."""
    for campo in Settings.model_fields:
        monkeypatch.delenv(campo.upper(), raising=False)
    yield


@pytest.fixture
def make_settings(tmp_path: Path) -> Callable[..., Settings]:
    """Construye Settings sin leer el .env del proyecto, con rutas en un directorio temporal."""

    def _make(**overrides: Any) -> Settings:
        base: dict[str, Any] = {
            "environment": "test",
            "log_json": False,
            "checkpointer": "memory",
            "chroma_dir": tmp_path / "chroma",
            "sqlite_checkpoint_path": tmp_path / "checkpoints.sqlite",
            "company_profile_path": COMPANY_PROFILE,
            "observability_backend": "none",
        }
        base.update(overrides)
        return Settings(_env_file=None, **base)  # type: ignore[call-arg]

    return _make


@pytest.fixture
def settings(make_settings: Callable[..., Settings]) -> Settings:
    return make_settings()


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Define variables de entorno para un test (se restauran solas al terminar)."""

    def _set(**valores: str) -> None:
        for clave, valor in valores.items():
            monkeypatch.setenv(clave, valor)

    return _set
