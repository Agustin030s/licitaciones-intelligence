"""Herramientas DETERMINISTAS del agente de elegibilidad.

Regla de oro: el LLM nunca hace cuentas. Elige qué herramienta llamar y con qué
datos del pliego; los números (garantías, plazos, ratios, puntaje) los calcula
este módulo en Python, con Decimal para los montos (un float redondea mal los
pesos: 0.1 + 0.2 != 0.3).

Cada herramienta devuelve un `ResultadoElegibilidad` con:
- calculos: los Calculo que van al estado (con fórmula y entradas, auditables);
- evaluacion: el EvaluacionRequisito que aporta al informe (si corresponde);
- riesgos: advertencias que no excluyen pero el humano debe ver.

Los umbrales de "política interna" (liquidez mínima, concentración) NO son
normativa: son criterios de la empresa ficticia, declarados acá como constantes
para que sean visibles y discutibles.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel, Field

from backend.domain.company import PerfilEmpresa, ProyectoExperiencia, normalizar
from backend.domain.licitacion import (
    Calculo,
    EstadoRequisito,
    EvaluacionRequisito,
    InformeElegibilidad,
    Recomendacion,
    RequisitoExperiencia,
)
from backend.tools.base import ToolOutput, como_resultado, error_de_herramienta

# --- Política interna (ficticia) -------------------------------------------
LIQUIDEZ_MINIMA = Decimal("1.0")
# Si un contrato supera la mitad de la facturación anual promedio, la empresa
# concentra demasiado riesgo en un solo cliente.
RATIO_CONCENTRACION_RIESGO = Decimal("0.5")
# Menos de 5 días hábiles para preparar la oferta es un riesgo operativo.
DIAS_HABILES_MINIMOS = 5

# Peso de cada evaluación en el puntaje: un requisito excluyente vale el doble.
PESO_EXCLUYENTE = 2
PESO_DESEABLE = 1
VALOR_ESTADO = {EstadoRequisito.CUMPLE: 1.0, EstadoRequisito.SIN_DATOS: 0.5, EstadoRequisito.NO_CUMPLE: 0.0}

CENTAVO = Decimal("0.01")


def _dec(valor: float | Decimal | int) -> Decimal:
    # str() evita arrastrar el error binario del float: Decimal(0.1) = 0.1000000000000000055...
    return valor if isinstance(valor, Decimal) else Decimal(str(valor))


def _ars(valor: Decimal) -> str:
    """Formato argentino para la evidencia: 1234567.8 -> '$ 1.234.567,80'."""
    entero, decimales = f"{valor.quantize(CENTAVO, ROUND_HALF_UP):,.2f}".split(".")
    return f"$ {entero.replace(',', '.')},{decimales}"


# ---------------------------------------------------------------------------
# Salidas
# ---------------------------------------------------------------------------
class ResultadoElegibilidad(ToolOutput):
    calculos: list[Calculo] = Field(default_factory=list)
    evaluacion: EvaluacionRequisito | None = None
    riesgos: list[str] = Field(default_factory=list)
    # No cambian la recomendación: información para el humano (p. ej. proceso cerrado).
    avisos: list[str] = Field(default_factory=list)
    proceso_cerrado: bool = False


class ResultadoExperiencia(ResultadoElegibilidad):
    antecedentes_que_califican: list[str] = Field(default_factory=list)


class ResumenPerfil(ToolOutput):
    razon_social: str = ""
    inscripta_sipro: bool = False
    rubros: list[str] = Field(default_factory=list)
    provincias: list[str] = Field(default_factory=list)
    certificaciones_vigentes: list[str] = Field(default_factory=list)
    certificaciones_vencidas: list[str] = Field(default_factory=list)
    facturacion_promedio_ars: float = 0.0
    liquidez_corriente: float = 0.0
    capacidad_contratacion_ars: float | None = None
    antecedentes: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Funciones puras (las usan las herramientas y el código del agente)
# ---------------------------------------------------------------------------
def calcular_garantia(
    monto_ars: float | Decimal, porcentaje: float, *, concepto: str = "oferta", licitacion_id: str | None = None
) -> Calculo:
    """Garantía = monto × porcentaje / 100, redondeada al centavo."""
    monto, pct = _dec(monto_ars), _dec(porcentaje)
    if monto <= 0:
        raise ValueError("El monto debe ser positivo.")
    if not Decimal(0) < pct <= Decimal(100):
        raise ValueError("El porcentaje debe estar entre 0 y 100 (ej. 5 = 5 %).")
    valor = (monto * pct / 100).quantize(CENTAVO, ROUND_HALF_UP)
    return Calculo(
        nombre=f"garantia_{concepto}_ars",
        valor=float(valor),
        unidad="ARS",
        formula="monto × porcentaje / 100",
        entradas={"monto_ars": float(monto), "porcentaje": float(pct)},
        licitacion_id=licitacion_id,
    )


def dias_habiles_entre(desde: date, hasta: date) -> int:
    """Días de lunes a viernes en (desde, hasta]. Negativo si `hasta` ya pasó.

    No descuenta feriados (no hay un calendario oficial cargado): se declara
    como supuesto en la fórmula del cálculo.
    """
    signo = 1 if hasta >= desde else -1
    inicio, fin = (desde, hasta) if signo == 1 else (hasta, desde)
    total = sum(1 for n in range(1, (fin - inicio).days + 1) if (inicio + timedelta(days=n)).weekday() < 5)
    return signo * total


AVISO_RETROSPECTIVO = "Proceso cerrado: análisis retrospectivo"


def dias_hasta(
    fecha: date, referencia: date, *, evento: str = "apertura", licitacion_id: str | None = None
) -> ResultadoElegibilidad:
    """Días corridos y hábiles desde la FECHA DE REFERENCIA del análisis hasta `fecha`.

    La referencia es el `as_of_date` del run (por defecto, hoy). Si la apertura ya pasó, el
    proceso está CERRADO: no es un incumplimiento de la empresa (no tiene sentido castigarla por
    el calendario) sino un análisis retrospectivo. No se agrega la evaluación de plazo y se marca
    `proceso_cerrado`; el informe lo informa en `avisos` y la respuesta lo dice explícitamente.
    """
    corridos = (fecha - referencia).days
    habiles = dias_habiles_entre(referencia, fecha)
    entradas: dict[str, float | str] = {"fecha": fecha.isoformat(), "fecha_referencia": referencia.isoformat()}
    calculos = [
        Calculo(
            nombre=f"dias_hasta_{evento}",
            valor=corridos,
            unidad="días corridos",
            formula="fecha − fecha de referencia",
            entradas=entradas,
            licitacion_id=licitacion_id,
        ),
        Calculo(
            nombre=f"dias_habiles_hasta_{evento}",
            valor=habiles,
            unidad="días hábiles",
            formula="días de lunes a viernes entre la fecha de referencia y la fecha (supuesto: sin feriados)",
            entradas=entradas,
            licitacion_id=licitacion_id,
        ),
    ]
    if evento == "apertura" and corridos < 0:
        return ResultadoElegibilidad(
            calculos=calculos,
            proceso_cerrado=True,
            avisos=[
                f"{AVISO_RETROSPECTIVO}: la apertura fue el {fecha.isoformat()}, {-corridos} días antes de la "
                f"fecha de referencia ({referencia.isoformat()}). El plazo vencido no se evalúa como "
                "incumplimiento de la empresa; para simular una presentación usá as_of_date."
            ],
        )
    riesgos: list[str] = []
    evaluacion = None
    if evento == "apertura":
        evaluacion = EvaluacionRequisito(
            requisito="Presentar la oferta antes de la apertura",
            categoria="plazo",
            excluyente=True,
            estado=EstadoRequisito.CUMPLE,
            evidencia=f"Faltan {corridos} días corridos ({habiles} hábiles) para la apertura del "
            f"{fecha.isoformat()} (fecha de referencia: {referencia.isoformat()}).",
        )
        if habiles < DIAS_HABILES_MINIMOS:
            riesgos.append(f"Quedan solo {habiles} días hábiles para preparar la oferta.")
    elif evento == "consultas" and corridos < 0:
        riesgos.append(f"El plazo de consultas venció el {fecha.isoformat()}: ya no se pueden pedir aclaraciones.")
    return ResultadoElegibilidad(calculos=calculos, evaluacion=evaluacion, riesgos=riesgos)


_STOPWORDS = frozenset({"servicio", "servicios", "para", "sistema", "sistemas", "provision", "contratacion", "otros"})


def _raices(texto: str) -> set[str]:
    """Raíces de 6 letras: "informáticos" e "informática" comparten "inform"."""
    return {t[:6] for t in re.findall(r"[a-z]{4,}", normalizar(texto)) if t not in _STOPWORDS}


def coincide_rubro(rubro: str, proyecto: ProyectoExperiencia) -> bool:
    return bool(_raices(rubro) & _raices(f"{proyecto.rubro} {proyecto.nombre} {proyecto.descripcion}"))


def comparar_experiencia(requisito: RequisitoExperiencia, perfil: PerfilEmpresa, hoy: date) -> ResultadoExperiencia:
    """Cuenta los antecedentes del perfil que cumplen TODOS los criterios del requisito."""
    criterios: list[str] = []
    candidatos = list(perfil.experiencia)
    if requisito.rubro:
        candidatos = [p for p in candidatos if coincide_rubro(requisito.rubro, p)]
        criterios.append(f"rubro '{requisito.rubro}'")
    if requisito.monto_minimo_ars:
        minimo = _dec(requisito.monto_minimo_ars)
        candidatos = [p for p in candidatos if p.monto_ars >= minimo]
        criterios.append(f"monto ≥ {_ars(minimo)}")
    if requisito.anios_ventana:
        desde = hoy.year - requisito.anios_ventana
        candidatos = [p for p in candidatos if p.anio >= desde]
        criterios.append(f"desde {desde}")
    if requisito.sector_publico:
        candidatos = [p for p in candidatos if p.sector_publico]
        criterios.append("sector público")

    if not criterios and not requisito.cantidad_minima_contratos:
        return ResultadoExperiencia(
            evaluacion=EvaluacionRequisito(
                requisito=requisito.descripcion,
                categoria="experiencia",
                excluyente=True,
                estado=EstadoRequisito.SIN_DATOS,
                evidencia="El requisito no trae criterios cuantificables (rubro, monto, cantidad o antigüedad): "
                "revisar a mano.",
            )
        )

    requeridos = requisito.cantidad_minima_contratos or 1
    nombres = [f"{p.nombre} ({p.organismo}, {p.anio}, {_ars(p.monto_ars)})" for p in candidatos]
    detalle = ", ".join(criterios) or "sin otros criterios"
    cumple = len(candidatos) >= requeridos
    evaluacion = EvaluacionRequisito(
        requisito=requisito.descripcion,
        categoria="experiencia",
        excluyente=True,
        estado=EstadoRequisito.CUMPLE if cumple else EstadoRequisito.NO_CUMPLE,
        evidencia=f"{len(candidatos)} antecedente(s) cumplen ({detalle}); se exigen {requeridos}.",
        brecha=None if cumple else f"Faltan {requeridos - len(candidatos)} antecedente(s) con {detalle}.",
    )
    calculo = Calculo(
        # Un pliego puede exigir varios requisitos de experiencia: el nombre los distingue.
        nombre=f"antecedentes_que_califican: {requisito.descripcion[:60]}",
        valor=len(candidatos),
        unidad="contratos",
        formula="antecedentes del perfil que cumplen todos los criterios del requisito",
        entradas={"criterios": detalle, "requeridos": requeridos},
    )
    return ResultadoExperiencia(calculos=[calculo], evaluacion=evaluacion, antecedentes_que_califican=nombres)


def evaluar_capacidad_financiera(
    monto_ars: float | Decimal, perfil: PerfilEmpresa, *, licitacion_id: str | None = None
) -> ResultadoElegibilidad:
    monto = _dec(monto_ars)
    if monto <= 0:
        raise ValueError("El monto debe ser positivo.")
    cf = perfil.capacidad_financiera
    promedio = perfil.facturacion_promedio(3)
    ratio = (monto / promedio).quantize(Decimal("0.0001"), ROUND_HALF_UP)
    liquidez = cf.liquidez_corriente
    calculos = [
        Calculo(
            nombre="ratio_monto_facturacion",
            valor=float(ratio),
            unidad="ratio",
            formula="monto estimado / facturación anual promedio (3 años)",
            entradas={"monto_ars": float(monto), "facturacion_promedio_ars": float(promedio)},
            licitacion_id=licitacion_id,
        ),
        Calculo(
            nombre="liquidez_corriente",
            valor=float(liquidez),
            unidad="ratio",
            formula="activo corriente / pasivo corriente",
            entradas={
                "activo_corriente_ars": float(cf.activo_corriente_ars),
                "pasivo_corriente_ars": float(cf.pasivo_corriente_ars),
            },
            licitacion_id=licitacion_id,
        ),
    ]
    riesgos: list[str] = []
    brecha: str | None = None
    excluyente = False
    if cf.capacidad_contratacion_ars is not None:
        margen = cf.capacidad_contratacion_ars - monto
        calculos.append(
            Calculo(
                nombre="margen_capacidad_contratacion_ars",
                valor=float(margen),
                unidad="ARS",
                formula="capacidad de contratación − monto estimado",
                entradas={
                    "capacidad_contratacion_ars": float(cf.capacidad_contratacion_ars),
                    "monto_ars": float(monto),
                },
                licitacion_id=licitacion_id,
            )
        )
        if margen < 0:
            brecha, excluyente = (
                f"La capacidad de contratación ({_ars(cf.capacidad_contratacion_ars)}) "
                f"no alcanza el monto ({_ars(monto)}).",
                True,
            )
    if brecha is None and liquidez < LIQUIDEZ_MINIMA:
        brecha = f"Liquidez corriente {liquidez} menor que la mínima de la política interna ({LIQUIDEZ_MINIMA})."
    if ratio > RATIO_CONCENTRACION_RIESGO:
        riesgos.append(
            f"El contrato equivale al {(ratio * 100).quantize(Decimal('0.1'))} % de la facturación anual promedio."
        )
    evaluacion = EvaluacionRequisito(
        requisito="Capacidad económico-financiera para el monto estimado",
        categoria="financiero",
        excluyente=excluyente,
        estado=EstadoRequisito.NO_CUMPLE if brecha else EstadoRequisito.CUMPLE,
        evidencia=f"Monto {_ars(monto)}; facturación promedio {_ars(promedio)} (ratio {ratio}); liquidez {liquidez}.",
        brecha=brecha,
    )
    return ResultadoElegibilidad(calculos=calculos, evaluacion=evaluacion, riesgos=riesgos)


def resumen_perfil(perfil: PerfilEmpresa, hoy: date) -> ResumenPerfil:
    vigentes = perfil.certificaciones_vigentes(hoy)
    cf = perfil.capacidad_financiera
    return ResumenPerfil(
        razon_social=perfil.razon_social,
        inscripta_sipro=perfil.inscripta_sipro,
        rubros=perfil.rubros,
        provincias=perfil.provincias,
        certificaciones_vigentes=[f"{c.nombre} (hasta {c.vigente_hasta})" for c in vigentes],
        certificaciones_vencidas=[
            f"{c.nombre} (venció {c.vigente_hasta})" for c in perfil.certificaciones if c not in vigentes
        ],
        facturacion_promedio_ars=float(perfil.facturacion_promedio(3)),
        liquidez_corriente=float(cf.liquidez_corriente),
        capacidad_contratacion_ars=None
        if cf.capacidad_contratacion_ars is None
        else float(cf.capacidad_contratacion_ars),
        antecedentes=[
            f"{p.nombre} | {p.rubro} | {p.anio} | {_ars(p.monto_ars)} | {'público' if p.sector_publico else 'privado'}"
            for p in perfil.experiencia
        ],
    )


# --- Controles que hace el código sin herramienta del LLM -------------------
def evaluar_sipro(perfil: PerfilEmpresa) -> EvaluacionRequisito:
    """La inscripción en SIPRO es condición para ser adjudicatario en la APN."""
    inscripta = perfil.inscripta_sipro
    return EvaluacionRequisito(
        requisito="Inscripción en SIPRO",
        categoria="documental",
        excluyente=True,
        estado=EstadoRequisito.CUMPLE if inscripta else EstadoRequisito.NO_CUMPLE,
        evidencia="La empresa figura inscripta en SIPRO." if inscripta else "La empresa no figura inscripta en SIPRO.",
        brecha=None if inscripta else "Inscribirse en SIPRO antes de la adjudicación.",
    )


def evaluar_provincia(provincia: str | None, perfil: PerfilEmpresa) -> EvaluacionRequisito | None:
    """No excluye (se puede viajar), pero sin presencia local el costo y el riesgo suben."""
    if not provincia:
        return None
    opera = perfil.opera_en(provincia)
    return EvaluacionRequisito(
        requisito=f"Prestación en {provincia}",
        categoria="geografico",
        excluyente=False,
        estado=EstadoRequisito.CUMPLE if opera else EstadoRequisito.NO_CUMPLE,
        evidencia=f"Provincias con operación: {', '.join(perfil.provincias)}.",
        brecha=None if opera else f"Sin presencia en {provincia}: prever traslados o un socio local.",
    )


_RE_CERT = re.compile(r"\b(?:ISO(?:\s*/\s*IEC)?\s*(\d{4,5})|(CMMI))", re.I)


def evaluar_certificaciones(documentacion: list[str], perfil: PerfilEmpresa, hoy: date) -> list[EvaluacionRequisito]:
    """Cada certificación ISO o CMMI que pide el pliego se cruza con las del perfil (y su vigencia)."""
    evaluaciones: list[EvaluacionRequisito] = []
    vistas: set[str] = set()
    for item in documentacion:
        for numero, cmmi in _RE_CERT.findall(item):
            clave = (numero or cmmi).lower()
            if clave in vistas:
                continue
            vistas.add(clave)
            propias = [c for c in perfil.certificaciones if clave in normalizar(c.nombre).replace(" ", "")]
            vigente = next((c for c in propias if c.vigente_en(hoy)), None)
            vencida = next((c for c in propias if not c.vigente_en(hoy)), None)
            if vigente:
                estado, evidencia, brecha = (
                    EstadoRequisito.CUMPLE,
                    f"{vigente.nombre} vigente hasta {vigente.vigente_hasta}.",
                    None,
                )
            elif vencida:
                estado, evidencia, brecha = (
                    EstadoRequisito.NO_CUMPLE,
                    f"{vencida.nombre} venció el {vencida.vigente_hasta}.",
                    f"Renovar {vencida.nombre} antes de la apertura.",
                )
            else:
                estado, evidencia, brecha = (
                    EstadoRequisito.NO_CUMPLE,
                    "La empresa no tiene esa certificación.",
                    f"Obtener la certificación pedida: {item}.",
                )
            evaluaciones.append(
                EvaluacionRequisito(
                    requisito=item,
                    categoria="tecnico",
                    excluyente=True,
                    estado=estado,
                    evidencia=evidencia,
                    brecha=brecha,
                )
            )
    return evaluaciones


def consolidar_informe(
    licitacion_id: str,
    evaluaciones: list[EvaluacionRequisito],
    riesgos: list[str],
    *,
    fecha_referencia: date | None = None,
    proceso_cerrado: bool = False,
    avisos: list[str] | None = None,
) -> InformeElegibilidad:
    """Puntaje y recomendación, SIEMPRE por código.

    - puntaje = 100 × Σ(peso × valor) / Σ(peso); cumple = 1, sin datos = 0,5, no cumple = 0;
      un requisito excluyente pesa el doble.
    - NO_PRESENTARSE si falla un excluyente; PRESENTARSE_CON_RIESGOS si falla uno deseable,
      falta información o hay riesgos; PRESENTARSE solo si todo se verificó y cumple.
    """
    pesos = [PESO_EXCLUYENTE if e.excluyente else PESO_DESEABLE for e in evaluaciones]
    puntaje = round(
        100 * sum(p * VALOR_ESTADO[e.estado] for p, e in zip(pesos, evaluaciones, strict=True)) / sum(pesos)
    )
    sin_datos = [e.requisito for e in evaluaciones if e.estado is EstadoRequisito.SIN_DATOS]
    riesgos = [*riesgos, *(f"Sin datos para verificar: {r}." for r in sin_datos)]
    if any(e.excluyente and e.estado is EstadoRequisito.NO_CUMPLE for e in evaluaciones):
        recomendacion = Recomendacion.NO_PRESENTARSE
    elif riesgos or any(e.estado is EstadoRequisito.NO_CUMPLE for e in evaluaciones):
        recomendacion = Recomendacion.PRESENTARSE_CON_RIESGOS
    else:
        recomendacion = Recomendacion.PRESENTARSE
    return InformeElegibilidad(
        licitacion_id=licitacion_id,
        recomendacion=recomendacion,
        puntaje=puntaje,
        evaluaciones=evaluaciones,
        brechas=[e.brecha for e in evaluaciones if e.brecha],
        riesgos=list(dict.fromkeys(riesgos)),
        fecha_referencia=fecha_referencia,
        proceso_cerrado=proceso_cerrado,
        avisos=list(dict.fromkeys(avisos or [])),
    )


# ---------------------------------------------------------------------------
# Herramientas LangChain
# ---------------------------------------------------------------------------
class CalcularGarantiaArgs(BaseModel):
    monto_ars: float = Field(description="Monto base en pesos (el estimado del pliego).")
    porcentaje: float = Field(description="Porcentaje del pliego: 5 significa 5 %.")
    concepto: Literal["oferta", "cumplimiento", "impugnacion"] = "oferta"


class DiasHastaArgs(BaseModel):
    fecha: date = Field(description="Fecha del evento (AAAA-MM-DD).")
    evento: Literal["apertura", "consultas", "otro"] = "apertura"
    as_of_date: date | None = Field(
        default=None,
        description="Fecha de referencia del análisis (AAAA-MM-DD). Omitila: por defecto es la del run.",
    )


class CompararExperienciaArgs(BaseModel):
    requisito: RequisitoExperiencia


class CapacidadFinancieraArgs(BaseModel):
    monto_ars: float = Field(description="Monto estimado de la contratación, en pesos.")


class SinArgs(BaseModel):
    pass


class EligibilityToolkit:
    """Herramientas de elegibilidad. El perfil y el reloj se inyectan: `hoy` devuelve la FECHA DE
    REFERENCIA del análisis (el as_of_date del run, o la fecha real), en los tests una fija."""

    def __init__(
        self,
        perfil: Callable[[], PerfilEmpresa],
        hoy: Callable[[], date] = date.today,
        licitacion_id: str | None = None,
    ) -> None:
        self.perfil = perfil
        self.hoy = hoy
        self.licitacion_id = licitacion_id

    def tools(self) -> list[BaseTool]:
        kit = self

        @tool("calcular_garantia", args_schema=CalcularGarantiaArgs, response_format="content_and_artifact")
        def calcular_garantia_tool(
            monto_ars: float, porcentaje: float, concepto: str = "oferta"
        ) -> tuple[str, ResultadoElegibilidad]:
            """Calcula el monto de una garantía (oferta, cumplimiento o impugnación) en pesos."""
            try:
                calculo = calcular_garantia(monto_ars, porcentaje, concepto=concepto, licitacion_id=kit.licitacion_id)
                salida = ResultadoElegibilidad(calculos=[calculo])
            except Exception as exc:  # argumentos inválidos: el LLM puede corregirlos
                salida = error_de_herramienta(ResultadoElegibilidad, "calcular_garantia", exc)
            return como_resultado(salida)

        @tool("dias_hasta", args_schema=DiasHastaArgs, response_format="content_and_artifact")
        def dias_hasta_tool(
            fecha: date, evento: str = "apertura", as_of_date: date | None = None
        ) -> tuple[str, ResultadoElegibilidad]:
            """Días corridos y hábiles desde la fecha de referencia del análisis hasta una fecha del pliego."""
            referencia = as_of_date or kit.hoy()
            return como_resultado(dias_hasta(fecha, referencia, evento=evento, licitacion_id=kit.licitacion_id))

        @tool("comparar_experiencia", args_schema=CompararExperienciaArgs, response_format="content_and_artifact")
        def comparar_experiencia_tool(requisito: RequisitoExperiencia) -> tuple[str, ResultadoExperiencia]:
            """Compara un requisito de experiencia del pliego con los antecedentes de la empresa."""
            try:
                salida = comparar_experiencia(requisito, kit.perfil(), kit.hoy())
            except Exception as exc:
                salida = error_de_herramienta(ResultadoExperiencia, "comparar_experiencia", exc)
            return como_resultado(salida)

        @tool(
            "evaluar_capacidad_financiera", args_schema=CapacidadFinancieraArgs, response_format="content_and_artifact"
        )
        def capacidad_tool(monto_ars: float) -> tuple[str, ResultadoElegibilidad]:
            """Evalúa si la empresa puede afrontar el monto (capacidad, facturación y liquidez)."""
            try:
                salida = evaluar_capacidad_financiera(monto_ars, kit.perfil(), licitacion_id=kit.licitacion_id)
            except Exception as exc:
                salida = error_de_herramienta(ResultadoElegibilidad, "evaluar_capacidad_financiera", exc)
            return como_resultado(salida)

        @tool("cargar_perfil_empresa", args_schema=SinArgs, response_format="content_and_artifact")
        def cargar_perfil_tool() -> tuple[str, ResumenPerfil]:
            """Resumen del perfil de Andes Tecnología S.A.: rubros, antecedentes, certificaciones y finanzas."""
            try:
                salida = resumen_perfil(kit.perfil(), kit.hoy())
            except Exception as exc:  # p. ej. el JSON del perfil no existe
                salida = error_de_herramienta(ResumenPerfil, "cargar_perfil_empresa", exc)
            return como_resultado(salida)

        return [calcular_garantia_tool, dias_hasta_tool, comparar_experiencia_tool, capacidad_tool, cargar_perfil_tool]
