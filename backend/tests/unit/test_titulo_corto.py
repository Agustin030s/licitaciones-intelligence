"""Título corto de cada licitación (objeto abreviado + organismo) para la barra lateral."""

from __future__ import annotations

import pytest

from backend.app.serializers import titulo_corto
from backend.rag.models import PliegoMetadata


@pytest.mark.parametrize(
    ("organismo", "objeto", "esperado"),
    [
        (
            "Ministerio del Interior",
            "Servicio de desarrollo de software - Sistema de Registro Único de Audiencias de Gestión de Intereses",
            "Desarrollo de software, Ministerio del Interior",
        ),
        (
            "Instituto Nacional de la Propiedad Industrial (INPI)",
            "Servicio de mantenimiento y actualización de software",
            "Mantenimiento y actualización de software, INPI",
        ),
        (
            "Instituto Nacional Central Único Coordinador de Ablación e Implante (INCUCAI)",
            "Reingeniería de software SINTRA",
            "Reingeniería de software SINTRA, INCUCAI",
        ),
        (
            "Hospital Militar Central 601 (Estado Mayor General del Ejército)",
            "Mantenimiento de software del banco de sangre intrahospitalario (2do llamado)",
            "Mantenimiento de software del banco de sangre…, Hospital Militar Central 601",
        ),
        (
            "Prefectura Naval Argentina",
            "Adquisición de licencias de software antivirus y licencias de software para renovación y ampliación",
            "Licencias de software antivirus y licencias…, Prefectura Naval Argentina",
        ),
    ],
)
def test_titulo_corto(organismo: str, objeto: str, esperado: str) -> None:
    assert titulo_corto(PliegoMetadata(id="pliego-x-2025-1", organismo=organismo, objeto=objeto)) == esperado


def test_sin_datos() -> None:
    assert titulo_corto(PliegoMetadata(id="pliego-x-2025-1")) is None
