"""`registrar_oportunidad`: la única acción con efectos secundarios del sistema.

Simula el alta de una oportunidad en un CRM escribiéndola en un "outbox" de
Redis (patrón outbox: otro proceso la tomaría de la lista y la enviaría al CRM
real). NINGÚN agente la tiene entre sus herramientas: solo la ejecuta el nodo
execute_action del grafo, después de una aprobación humana (ver agents/hitl.py).

Idempotencia: si el worker se cae DESPUÉS de escribir pero ANTES de guardar el
checkpoint, el nodo se re-ejecuta al reanudar. SET NX sobre una clave derivada
del thread y la licitación evita dar de alta dos veces la misma oportunidad.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel, Field

from backend.domain.licitacion import DOC_ID_PATTERN, Recomendacion
from backend.tools.base import ToolOutput, como_resultado, error_de_herramienta


class Oportunidad(BaseModel):
    oportunidad_id: str
    licitacion_id: str
    recomendacion: Recomendacion
    responsable: str
    puntaje: int | None = None
    comentario: str | None = None
    registrada_at: datetime
    duplicada: bool = Field(default=False, description="True si ya existía (reintento idempotente).")


class RegistrarOportunidadArgs(BaseModel):
    licitacion_id: str = Field(pattern=DOC_ID_PATTERN)
    recomendacion: Recomendacion
    responsable: str = Field(min_length=2, max_length=80)
    puntaje: int | None = None
    comentario: str | None = Field(default=None, max_length=500)
    clave_idempotencia: str | None = Field(default=None, max_length=200)


class ResultadoRegistro(ToolOutput):
    oportunidad: Oportunidad | None = None


class CrmOutbox:
    """Outbox del CRM sobre un cliente `redis.asyncio` (en los tests, fakeredis)."""

    def __init__(self, redis: Any, key: str, idempotencia_ttl_s: int = 7 * 24 * 3600) -> None:
        self.redis = redis
        self.key = key
        self.idempotencia_ttl_s = idempotencia_ttl_s

    async def registrar(self, args: RegistrarOportunidadArgs) -> Oportunidad:
        oportunidad = Oportunidad(
            oportunidad_id=f"opp_{uuid.uuid4().hex[:12]}",
            licitacion_id=args.licitacion_id,
            recomendacion=args.recomendacion,
            responsable=args.responsable,
            puntaje=args.puntaje,
            comentario=args.comentario,
            registrada_at=datetime.now(UTC),
        )
        payload = oportunidad.model_dump_json()
        if args.clave_idempotencia:
            clave = f"{self.key}:idem:{args.clave_idempotencia}"
            nueva = await self.redis.set(clave, payload, nx=True, ex=self.idempotencia_ttl_s)
            if not nueva:
                previa = Oportunidad.model_validate_json(await self.redis.get(clave))
                return previa.model_copy(update={"duplicada": True})
        await self.redis.lpush(self.key, payload)
        return oportunidad

    async def listar(self, limite: int = 50) -> list[Oportunidad]:
        """Las más recientes primero (LPUSH agrega a la izquierda)."""
        crudos = await self.redis.lrange(self.key, 0, limite - 1)
        return [Oportunidad.model_validate(json.loads(c)) for c in crudos]

    def tool(self) -> BaseTool:
        outbox = self

        @tool("registrar_oportunidad", args_schema=RegistrarOportunidadArgs, response_format="content_and_artifact")
        async def registrar_oportunidad(
            licitacion_id: str,
            recomendacion: Recomendacion,
            responsable: str,
            puntaje: int | None = None,
            comentario: str | None = None,
            clave_idempotencia: str | None = None,
        ) -> tuple[str, ResultadoRegistro]:
            """Registra la licitación como oportunidad en el CRM. EFECTO SECUNDARIO:
            solo se ejecuta después de una aprobación humana."""
            args = RegistrarOportunidadArgs(
                licitacion_id=licitacion_id,
                recomendacion=recomendacion,
                responsable=responsable,
                puntaje=puntaje,
                comentario=comentario,
                clave_idempotencia=clave_idempotencia,
            )
            try:
                salida = ResultadoRegistro(oportunidad=await outbox.registrar(args))
            except Exception as exc:  # Redis caído: el nodo decide qué hacer
                salida = error_de_herramienta(ResultadoRegistro, "registrar_oportunidad", exc)
            return como_resultado(salida)

        return registrar_oportunidad
