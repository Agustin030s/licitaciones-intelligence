"""Contrato frontend <-> API, verificado desde Python (corre aunque no esté instalado Node).

- Los tipos de TypeScript cubren todos los eventos SSE y estados de run del backend.
- Ninguna key en el código del frontend, y nada se guarda en localStorage salvo el tema.
"""

from __future__ import annotations

import re
import typing
from pathlib import Path

import pytest

from backend.app.schemas.runs import RunCreate
from backend.domain.runs import RunEvent, RunStatus

FRONTEND = Path(__file__).resolve().parents[3] / "frontend"
TIPOS = FRONTEND / "src" / "api" / "types.ts"

pytestmark = pytest.mark.skipif(not TIPOS.exists(), reason="frontend no presente")


def _fuentes() -> list[Path]:
    return [
        p
        for p in [*FRONTEND.joinpath("src").rglob("*"), FRONTEND / "index.html", FRONTEND / ".env.example"]
        if p.is_file() and p.suffix in {".ts", ".tsx", ".html", ".example"}
    ]


def _tipos_de_evento() -> set[str]:
    union = typing.get_args(typing.get_args(RunEvent)[0])  # Annotated[Union[...], discriminator]
    return {typing.get_args(m.model_fields["type"].annotation)[0] for m in union}


def test_todos_los_eventos_sse_estan_tipados() -> None:
    ts = TIPOS.read_text(encoding="utf-8")
    eventos = _tipos_de_evento()
    assert len(eventos) == 10
    faltan = sorted(e for e in eventos if f'type: "{e}"' not in ts)
    assert not faltan, f"Eventos sin tipo en types.ts: {faltan}"


def test_estados_de_run_iguales() -> None:
    ts = TIPOS.read_text(encoding="utf-8")
    declarados = set(re.findall(r'"([A-Z_]+)"', ts.split("export type RunStatus =", 1)[1].split(";", 1)[0]))
    assert declarados == {s.value for s in RunStatus}


def test_el_compositor_manda_los_campos_de_runcreate() -> None:
    cliente = (FRONTEND / "src" / "api" / "client.ts").read_text(encoding="utf-8")
    for campo in RunCreate.model_fields:
        assert campo in cliente, f"client.ts no conoce el campo {campo} de RunCreate"


def test_sin_keys_en_el_frontend() -> None:
    patron = re.compile(
        r"sk-ant-|ANTHROPIC_API_KEY|VOYAGE_API_KEY|APPROVAL_API_KEY|OPENAI_API_KEY|pa-[A-Za-z0-9_-]{20,}"
    )
    hallazgos = [f"{p.name}: {m.group(0)}" for p in _fuentes() for m in patron.finditer(p.read_text(encoding="utf-8"))]
    assert not hallazgos


def test_solo_el_tema_va_a_localstorage() -> None:
    usos = [
        (p.name, linea.strip())
        for p in _fuentes()
        if "test" not in p.parts
        for linea in p.read_text(encoding="utf-8").splitlines()
        if "localStorage.setItem" in linea or "sessionStorage" in linea
    ]
    assert usos and all('"tema"' in linea for _, linea in usos), usos
