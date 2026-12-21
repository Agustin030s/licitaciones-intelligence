"""Grafo completo con LLMs simulados: HITL (aprobar, rechazar, reanudar), refinamiento,
terminación garantizada, turnos y persistencia del checkpointer."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import fakeredis
import pytest
from langgraph.checkpoint.redis.jsonplus_redis import JsonPlusRedisSerializer
from langgraph.types import Command

from backend.agents import checkpointer as ckpt
from backend.agents.graph import GraphDeps, build_graph, export_mermaid, run_config, ruta_desde_supervisor
from backend.agents.research_agent import SalidaInvestigacion
from backend.agents.state import STATE_MODELS, initial_input
from backend.agents.supervisor import NO_INFO
from backend.core.config import Settings
from backend.domain.licitacion import Recomendacion
from backend.tests.agent_fakes import (
    HOY,
    LID,
    RESPUESTA_OK,
    FakeLLM,
    estructurado_escenario,
    guion_react,
    llms_escenario,
    perfil,
    requisitos,
    supervisor_guionado,
    toolkit,
)
from backend.tools.crm_tools import CrmOutbox

PREGUNTA = "¿Nos conviene presentarnos a esta licitación?"
APROBAR = {"approved": True, "approver": "ana.perez", "comment": "Avanzar."}
RECHAZAR = {"approved": False, "approver": "ana.perez", "comment": "No ahora."}


@pytest.fixture
def s(make_settings: Any) -> Settings:
    # Umbral alto: estos tests no pasan por la aprobación de presupuesto salvo que la pidan.
    return make_settings(hitl_cost_threshold_usd=10)


def deps(settings: Settings, **cambios: Any) -> GraphDeps:
    base: dict[str, Any] = {
        "settings": settings,
        "llms": llms_escenario(),
        "search": toolkit(),
        "perfil": perfil,
        "crm": CrmOutbox(fakeredis.FakeAsyncRedis(decode_responses=True), settings.crm_outbox_key),
        "hoy": lambda: HOY,
    }
    return GraphDeps(**(base | cambios))


async def correr(g: Any, entrada: Any, cfg: dict[str, Any]) -> tuple[Any, list[dict[str, Any]]]:
    """Corre hasta terminar o pausar; devuelve (snapshot, eventos custom)."""
    eventos = [chunk async for chunk in g.astream(entrada, cfg, stream_mode="custom")]
    return await g.aget_state(cfg), eventos


async def _grafo(settings: Settings, **cambios: Any) -> tuple[Any, GraphDeps]:
    d = deps(settings, **cambios)
    async with ckpt.open_checkpointer(settings) as saver:
        return build_graph(saver, d), d


# --- camino feliz + HITL de la acción ------------------------------------------------
async def test_analisis_completo_pide_aprobacion_y_registra_al_aprobar(s: Settings) -> None:
    g, d = await _grafo(s)
    cfg = run_config("thr_1", s)
    estado, eventos = await correr(g, initial_input(PREGUNTA, LID), cfg)

    assert estado.next == ("human_approval",)
    [pausa] = estado.interrupts
    assert pausa.value["fase"] == "accion" and pausa.value["accion"]["licitacion_id"] == LID
    v = estado.values
    assert v["validation"].passed and v["final_answer"] == RESPUESTA_OK
    assert v["eligibility"][-1].recomendacion is Recomendacion.PRESENTARSE
    assert [c.agent for c in v["contributions"] if c.agent not in ("supervisor",)] == [
        "cost_control",
        "research",
        "requirements",
        "eligibility",
        "synthesizer",
        "validation",
        "hitl",
    ]
    tipos = {e["type"] for e in eventos}
    assert {"agent.started", "agent.finished", "tool.called", "tool.result", "citation"} <= tipos
    assert d.crm is not None and await d.crm.listar() == []  # nada se registra antes de aprobar

    final = await g.ainvoke(Command(resume=APROBAR | {"responsable": "juan.diaz"}), cfg)
    opp = final["executed_action"]
    assert (
        opp.licitacion_id == LID and opp.responsable == "juan.diaz" and opp.recomendacion is Recomendacion.PRESENTARSE
    )
    assert [o.oportunidad_id for o in await d.crm.listar()] == [opp.oportunidad_id]
    assert final["approvals"][-1].approved and final["approvals"][-1].fase == "accion"
    assert (await g.aget_state(cfg)).next == ()


async def test_rechazar_la_accion_no_registra_nada(s: Settings) -> None:
    g, d = await _grafo(s)
    cfg = run_config("thr_2", s)
    await correr(g, initial_input(PREGUNTA, LID), cfg)
    final = await g.ainvoke(Command(resume=RECHAZAR), cfg)
    assert final["rejected"] and final.get("executed_action") is None
    assert final["final_answer"] == RESPUESTA_OK  # la respuesta se conserva; solo no se ejecuta la acción
    assert d.crm is not None and await d.crm.listar() == []


async def test_no_presentarse_no_propone_accion(s: Settings) -> None:
    sin_experiencia = perfil().model_copy(update={"inscripta_sipro": False})
    respuesta = RESPUESTA_OK.replace("PRESENTARSE (puntaje 100/100)", "NO_PRESENTARSE (puntaje 89/100)")
    g, _ = await _grafo(s, perfil=lambda: sin_experiencia, llms=llms_escenario(respuestas=[respuesta]))
    estado, _ = await correr(g, initial_input(PREGUNTA, LID), run_config("thr_3", s))
    assert estado.next == () and estado.interrupts == ()
    assert estado.values["eligibility"][-1].recomendacion is Recomendacion.NO_PRESENTARSE
    assert estado.values["pending_action"] is None


# --- HITL de presupuesto ---------------------------------------------------------
async def test_costo_sobre_el_umbral_pide_aprobacion_antes_de_ejecutar(make_settings: Any) -> None:
    s = make_settings(hitl_cost_threshold_usd=0.05)
    g, _ = await _grafo(s)
    cfg = run_config("thr_4", s)
    estado, _ = await correr(g, initial_input(PREGUNTA, LID), cfg)
    [pausa] = estado.interrupts
    assert pausa.value["fase"] == "presupuesto" and pausa.value["costo_estimado_usd"] > 0.05
    assert [c.agent for c in estado.values["contributions"]] == ["cost_control"]  # ningún agente gastó todavía

    final = await g.ainvoke(Command(resume=RECHAZAR), cfg)
    assert final["rejected"] and final["final_answer"].startswith("Ejecución cancelada")
    assert final["findings"] == []


async def test_aprobar_el_presupuesto_continua_hasta_la_accion(make_settings: Any) -> None:
    s = make_settings(hitl_cost_threshold_usd=0.05)
    g, _ = await _grafo(s)
    cfg = run_config("thr_5", s)
    await correr(g, initial_input(PREGUNTA, LID), cfg)
    await g.ainvoke(Command(resume=APROBAR), cfg)
    estado = await g.aget_state(cfg)
    assert [i.value["fase"] for i in estado.interrupts] == ["accion"]
    assert [a.fase for a in estado.values["approvals"]] == ["presupuesto"]


async def test_consulta_simple_no_pide_aprobacion_de_presupuesto(make_settings: Any) -> None:
    s = make_settings(hitl_cost_threshold_usd=0.05)
    sup = supervisor_guionado(["research", "synthesizer"])
    respuesta = "El Decreto 1030/2016 fija la garantía de oferta en el 5 % [compendio-test p.80]."
    g, _ = await _grafo(s, llms=llms_escenario(supervisor=sup, respuestas=[respuesta]))
    estado, _ = await correr(g, initial_input("¿Qué garantía de oferta fija la normativa?"), run_config("thr_6", s))
    assert estado.values["cost_estimate"].perfil == "consulta" and estado.values["cost_estimate"].costo_usd < 0.05
    assert estado.next == () and estado.values["validation"].passed


async def test_respuesta_invalida_de_aprobacion_falla(s: Settings) -> None:
    g, _ = await _grafo(s)
    cfg = run_config("thr_7", s)
    await correr(g, initial_input(PREGUNTA, LID), cfg)
    with pytest.raises(ValueError, match="approver"):
        await g.ainvoke(Command(resume={"approved": True}), cfg)


# --- fuera de alcance, refinamiento y terminación ------------------------------------
async def test_fuera_de_alcance_responde_sin_especialistas(s: Settings) -> None:
    g, _ = await _grafo(s, llms=llms_escenario(supervisor=supervisor_guionado(["finish"], fuera_de_alcance=True)))
    estado, _ = await correr(g, initial_input("¿Quién ganó el mundial 1986?"), run_config("thr_8", s))
    assert estado.values["final_answer"] == NO_INFO and estado.values["out_of_scope"]
    assert estado.next == () and {c.agent for c in estado.values["contributions"]} == {
        "cost_control",
        "supervisor",
        "hitl",
    }


async def test_validacion_rechaza_y_el_sintetizador_corrige(s: Settings) -> None:
    con_cita_inventada = RESPUESTA_OK + f" Ver también [{LID} p.9]."
    sup = supervisor_guionado(["research", "requirements", "eligibility", "synthesizer"])
    g, _ = await _grafo(s, llms=llms_escenario(supervisor=sup, respuestas=[con_cita_inventada, RESPUESTA_OK]))
    estado, _ = await correr(g, initial_input(PREGUNTA, LID), run_config("thr_9", s))
    v = estado.values
    validaciones = [c for c in v["contributions"] if c.agent == "validation"]
    assert [c.data["passed"] for c in validaciones] == [False, True]
    assert v["final_answer"] == RESPUESTA_OK and v["revision_counts"] == {"synthesizer": 1}


async def test_el_grafo_siempre_termina_aunque_el_llm_insista(make_settings: Any) -> None:
    s = make_settings(hitl_cost_threshold_usd=10, max_steps=8)
    terco = supervisor_guionado(["research"])  # siempre propone research
    vacio = FakeLLM(
        responder=guion_react(final="No encontré nada."),
        estructurado=lambda schema, e: SalidaInvestigacion(findings=[], resumen="nada", sin_resultados=True),
    )
    llms = replace(llms_escenario(supervisor=terco), researcher=vacio)
    g, _ = await _grafo(s, llms=llms)
    estado, _ = await correr(g, initial_input("¿Qué dice el pliego sobre penalidades?", LID), run_config("thr_10", s))
    v = estado.values
    # MAX_STEPS acota los agentes ejecutados; la decisión final de terminar no ejecuta ninguno.
    assert estado.next == () and v["step_count"] <= s.max_steps + 1
    agentes = [c.agent for c in v["contributions"] if c.agent not in ("supervisor", "cost_control", "hitl")]
    assert len(agentes) <= s.max_steps and agentes.count("research") == 1
    assert "eligibility" not in agentes  # sin requisitos, nunca se manda a evaluar
    notas = [n for c in v["contributions"] if c.agent == "supervisor" for n in c.data["notas"]]
    assert any("research ya informó" in n for n in notas)


def test_ruta_desconocida_pasa_por_el_control_de_acciones() -> None:
    from langgraph.graph import END

    from backend.agents.graph import FIN

    assert END == FIN
    assert ruta_desde_supervisor({"next_agent": "finish"}) == "propose_action"
    assert ruta_desde_supervisor({"next_agent": None}) == "propose_action"
    assert ruta_desde_supervisor({"next_agent": "eligibility"}) == "eligibility"


# --- turnos -------------------------------------------------------------------------
async def test_segundo_turno_reusa_artefactos_y_no_repregunta(s: Settings) -> None:
    sup = supervisor_guionado(["research", "requirements", "eligibility", "synthesizer", "synthesizer"])
    g, d = await _grafo(s, llms=llms_escenario(supervisor=sup))
    cfg = run_config("thr_11", s)
    await correr(g, initial_input(PREGUNTA, LID), cfg)
    await g.ainvoke(Command(resume=APROBAR), cfg)

    estado, _ = await correr(g, initial_input("Resumime de nuevo la recomendación"), cfg)  # sin licitacion_id
    v = estado.values
    assert v["turn"] == 2 and v["licitacion_id"] == LID  # se conserva la licitación del turno anterior
    assert v["step_count"] <= 3 and v["revision_counts"] == {}
    assert len(v["requirements"]) == 1  # no se volvieron a extraer
    assert estado.next == ()  # la oportunidad ya se aprobó en este thread: no se vuelve a preguntar
    assert d.crm is not None and len(await d.crm.listar()) == 1


# --- persistencia del checkpointer ----------------------------------------------------
async def test_reanudar_despues_de_un_reinicio_con_sqlite(make_settings: Any, tmp_path: Path) -> None:
    s = make_settings(
        checkpointer="sqlite", sqlite_checkpoint_path=tmp_path / "ckpt" / "c.sqlite", hitl_cost_threshold_usd=10
    )
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    cfg = run_config("thr_12", s)
    async with ckpt.open_checkpointer(s) as saver:
        g = build_graph(saver, deps(s, crm=CrmOutbox(redis, s.crm_outbox_key)))
        await correr(g, initial_input(PREGUNTA, LID), cfg)

    # "Reinicio": otra conexión, otro grafo y otros LLMs; el estado sale del archivo.
    async with ckpt.open_checkpointer(s) as saver:
        g = build_graph(saver, deps(s, crm=CrmOutbox(redis, s.crm_outbox_key)))
        pausado = await g.aget_state(cfg)
        assert pausado.next == ("human_approval",)
        assert type(pausado.values["requirements"][0]).__name__ == "RequisitosLicitacion"  # tipos reconstruidos
        final = await g.ainvoke(Command(resume=APROBAR), cfg)
    assert final["executed_action"].licitacion_id == LID
    assert (tmp_path / "ckpt" / "c.sqlite").exists()


async def test_memoria_guarda_un_checkpoint_por_paso(s: Settings) -> None:
    g, _ = await _grafo(s)
    cfg = run_config("thr_13", s)
    await correr(g, initial_input(PREGUNTA, LID), cfg)
    historia = [h async for h in g.aget_state_history(cfg)]
    assert len(historia) > 10  # uno por superstep: se puede inspeccionar (o reanudar) cualquier punto
    assert historia[0].next == ("human_approval",) and historia[-1].next == ("__start__",)


def test_serializador_de_redis_reconstruye_los_modelos() -> None:
    from backend.agents.state import Contribution, CostEstimate

    valores = {
        "requirements": [requisitos()],
        "contributions": [Contribution(agent="x", turn=1, step=0, summary="s")],
        "cost_estimate": CostEstimate(perfil="analisis", costo_usd=0.08, umbral_usd=0.05, tokens={"m": (1, 2)}),
    }
    serde = ckpt.redis_serializer()
    vuelta = serde.loads_typed(serde.dumps_typed(valores))
    assert vuelta == valores
    # Sin la lista de permitidos vuelven como dict: el error del M7 que esta lista evita.
    sin_lista = JsonPlusRedisSerializer()
    assert isinstance(sin_lista.loads_typed(serde.dumps_typed(valores))["requirements"][0], dict)


def test_la_lista_de_permitidos_cubre_todo_el_estado() -> None:
    nombres = {t.__name__ for t in ckpt.tipos_alcanzables(STATE_MODELS)}
    assert {
        "Cita",
        "Plazos",
        "RequisitoExperiencia",
        "CampoFaltante",
        "EvaluacionRequisito",
        "Recomendacion",
        "EstadoRequisito",
        "Oportunidad",
        "ApprovalRecord",
    } <= nombres
    assert ("backend", "domain", "licitacion", "Cita") in ckpt.allowed_json_modules()
    assert ("backend.domain.licitacion", "Cita") in ckpt.allowed_msgpack_modules()


async def test_checkpointer_redis_usa_el_serializador_estricto(
    monkeypatch: pytest.MonkeyPatch, make_settings: Any
) -> None:
    creados: list[Any] = []

    class FakeRedisSaver:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs, self.serde, self.cerrado = kwargs, None, False
            creados.append(self)

        async def asetup(self) -> None:
            self.setup = True

        async def __aexit__(self, *args: Any) -> None:
            self.cerrado = True

    import langgraph.checkpoint.redis.aio as redis_aio

    monkeypatch.setattr(redis_aio, "AsyncRedisSaver", FakeRedisSaver)
    s = make_settings(checkpointer="redis", run_ttl_seconds=3600)
    async with ckpt.open_checkpointer(s) as saver:
        assert saver.kwargs["ttl"] == {"default_ttl": 60, "refresh_on_read": True}
        assert isinstance(saver.serde, JsonPlusRedisSerializer)
    assert creados[0].cerrado


# --- diagrama ---------------------------------------------------------------------------
def test_export_mermaid(tmp_path: Path, settings: Settings) -> None:
    diagrama = export_mermaid(tmp_path / "graph.mmd", settings)
    assert (tmp_path / "graph.mmd").read_text(encoding="utf-8") == diagrama
    for arista in (
        "supervisor -.-> research",
        "propose_action -.-> human_approval",
        "human_approval -.-> execute_action",
        "prepare_run -.-> human_approval",
        "validation --> supervisor",
        "execute_action --> __end__",
    ):
        assert arista in diagrama
    assert "supervisor -.-> __end__" not in diagrama  # terminar SIEMPRE pasa por el control de acciones
    assert estructurado_escenario  # el escenario se reutiliza en los demás tests
