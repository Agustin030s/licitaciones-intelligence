# Resultados del smoke test

Generado por `scripts/smoke_test.py` el 2026-12-20 18:59:11 -0300. **7/7 casos OK.**

## Dónde ver las trazas en Phoenix

- UI: http://localhost:6006 → proyecto **`licitaciones-intelligence`**
- Rango horario: 2026-12-20 18:48:33 -0300 → 2026-12-20 18:59:11 -0300 (UTC: 2026-12-20 21:48:33 → 2026-12-20 21:59:11)
- Cada fila trae el `trace_id`; el `session.id` de cada traza es el `thread_id` de la conversación.
- El caso 6 es el run FAILED: su span raíz `run.execute` queda en **ERROR** con la excepción adjunta.

## Resumen

| # | Caso | Resultado | Estado | Latencia (s) | Espera HITL (s) | Costo (USD) | LLM calls | trace_id |
|---|---|---|---|---:|---:|---:|---:|---|
| 1 | Elegibilidad completa | ✅ | REJECTED | 136.03 | 0.11 | 0.0873 | 14 | `db015ec70f70b725f96c3ef494575423` |
| 2 | Normativa | ✅ | DONE | 67.29 | 0.05 | 0.0521 | 8 | `f5a9f7d860ccbcb413eb20eb8ea6a57a` |
| 3 | Comparación de dos licitaciones | ✅ | DONE | 183.6 | 0.06 | 0.1358 | 19 | `b948050e73df9d90db9ad447a1c9692e` |
| 4 | HITL aprobado | ✅ | DONE | 124.03 | 0.11 | 0.0774 | 14 | `80f86e982d3c2cd8ebb012ee49bb41b6` |
| 5 | Fuera de alcance | ✅ | DONE | 4.12 | 0.0 | 0.0055 | 1 | `4b90bf5be04f84dcb0c6a36ec328b7c4` |
| 6 | Falla forzada del vector store | ✅ | FAILED | 6.65 | 0.0 | 0.0054 | 0 | `c82d902364051eed4fb2a16d2c5b0014` |
| 7 | Proceso cerrado (retrospectivo) | ✅ | REJECTED | 115.98 | 0.11 | 0.0908 | 15 | `5b4885ec380b3d8ac72a8955352b641a` |

## Detalle por caso

### 1. Elegibilidad completa

> ¿Nos conviene presentarnos a esta licitación? ¿Cumplimos los requisitos? Calculá la garantía de oferta en pesos si el pliego da el monto.

- run `run_d66b439d4aa046da8fa66317f4e120ae` · thread `thr_ac73d3819af44a8da0bf44811a9d1f28` · agentes: cost_control, hitl, supervisor, requirements, eligibility, synthesizer, validation
- fecha de referencia (as_of_date): 2026-08-27
- pausas HITL: presupuesto, accion · eventos SSE: 256

- ✅ estado ∈ {DONE, REJECTED} — REJECTED
- ✅ hay requisitos extraídos
- ✅ recomendación válida — PRESENTARSE_CON_RIESGOS
- ✅ puntaje entre 0 y 100 — 75
- ✅ cálculos deterministas (si hay datos) — 2 cálculo(s); calculables: ['días a la apertura']
- ✅ participó eligibility_agent — ['cost_control', 'hitl', 'supervisor', 'requirements', 'eligibility', 'synthesizer', 'validation']
- ✅ si propuso registrar, quedó rechazado (no se ejecutó) — pausas: ['presupuesto', 'accion']
- ✅ el run usó la fecha de referencia — 2026-08-27
- ✅ informe medido contra esa fecha — 2026-08-27
- ✅ proceso abierto a esa fecha (no retrospectivo)
- ✅ plazo de apertura evaluado: cumple — Faltan 7 días corridos (5 hábiles) para la apertura del 2026-09-03 (fecha de referencia: 2026-08-27).
- ✅ hay fecha de apertura (pliego o portal COMPR.AR) — 2026-09-03
- ✅ la respuesta cita el portal — depende de la redacción del LLM
- ✅ hay respuesta final — 2760 caracteres
- ✅ la respuesta cita fuentes [doc_id p.N] — 20 fuentes
- ✅ hay tokens en streaming
- ✅ SSE: abre con run.started — 256 eventos
- ✅ SSE: cierra con run.completed — run.completed
- ✅ SSE: todos los eventos llevan el run_id

<details><summary>Respuesta (extracto)</summary>

**Recomendación: PRESENTARSE_CON_RIESGOS (puntaje 75/100).** Cumplimos lo evaluado en plazo e inscripción, pero hay una brecha geográfica y un dato económico que no se puede verificar. La garantía de oferta en pesos no se puede calcular.  **¿Cumplimos los requisitos? Parcialmente.** - **Plazo (cumple):** la apertura es el 2026-09-03 [COMPR.AR 101-0006-LPR26 (metadata.csv)]. Desde la fecha de referencia 2026-08-27 faltan 7 días corridos y 5 días hábiles (supuesto: sin feriados). - **SIPRO (cumple):** la empresa figura inscripta. - **Brecha, prestación en CABA (no cumple):** el informe marca "Si…

</details>

### 2. Normativa

> ¿Qué dice la normativa sobre la impugnación del dictamen de evaluación y en qué plazo se puede presentar?

- run `run_6de66cda297845639e2570e53c8d8bb1` · thread `thr_f38a01abcdcd4bd78cf221839acd56f8` · agentes: cost_control, hitl, supervisor, research, synthesizer, validation
- fecha de referencia (as_of_date): hoy
- pausas HITL: presupuesto · eventos SSE: 208

- ✅ estado ∈ {DONE} — DONE
- ✅ cita normativa (no pliegos) — compendio-onc-2023
- ✅ hay respuesta final — 2685 caracteres
- ✅ la respuesta cita fuentes [doc_id p.N] — 10 fuentes
- ✅ hay tokens en streaming
- ✅ SSE: abre con run.started — 208 eventos
- ✅ SSE: cierra con run.completed — run.completed
- ✅ SSE: todos los eventos llevan el run_id

<details><summary>Respuesta (extracto)</summary>

El dictamen de evaluación se puede impugnar dentro de los TRES (3) días. Para los oferentes el plazo corre desde la comunicación del dictamen [compendio-onc-2023 p.84]. Para quienes no son oferentes corre desde la difusión del dictamen en el sitio de la ONC o del sistema electrónico de contrataciones, previa integración de la garantía del art. 78 inc. d) [compendio-onc-2023 p.84]. El PUByCG (art. 31) repite el plazo de TRES (3) días desde la comunicación para los oferentes [compendio-onc-2023 p.233]. Antes de eso, el dictamen se comunica a todos los oferentes dentro de los DOS (2) días de emit…

</details>

### 3. Comparación de dos licitaciones

> Compará los requisitos de experiencia y de personal de las licitaciones pliego-mininterior-2025-81-0014 y pliego-minseguridad-2024-347-0015.

- run `run_0d084eae89e64c4f9e3ff493725ab0da` · thread `thr_1dbda31ec7a24c93b57058722139e5d8` · agentes: cost_control, hitl, supervisor, research, synthesizer, validation
- fecha de referencia (as_of_date): hoy
- pausas HITL: presupuesto · eventos SSE: 443

- ✅ estado ∈ {DONE} — DONE
- ✅ cita las DOS licitaciones — ambas
- ✅ hay respuesta final — 6323 caracteres
- ✅ la respuesta cita fuentes [doc_id p.N] — 18 fuentes
- ✅ hay tokens en streaming
- ✅ SSE: abre con run.started — 443 eventos
- ✅ SSE: cierra con run.completed — run.completed
- ✅ SSE: todos los eventos llevan el run_id

<details><summary>Respuesta (extracto)</summary>

Ambos pliegos piden experiencia comprobable, pero Mininterior fija umbrales cuantitativos al oferente (antigüedad, empleados, clientes) y exige 3 proyectos similares por profesional. Minseguridad pide menos al oferente, con certificaciones, y detalla más los perfiles técnicos y sus certificaciones.  **Eje 1: experiencia del oferente**  - **Mininterior:**   - Antigüedad: "Antigüedad en el mercado nacional de como mínimo DIEZ (10) años, comprobable mediante presentación de alta del CUIT en ARCA y estatuto constitutivo" [pliego-mininterior-2025-81-0014 p.4].   - Certificaciones: "TRES (3) Certifi…

</details>

### 4. HITL aprobado

> Analizá si nos conviene presentarnos y, si corresponde, registrala como oportunidad.

- run `run_48a46e8e889b4d44a9a6c968dcbc7432` · thread `thr_9565f8759dde49218277efbac464d5c7` · agentes: cost_control, hitl, supervisor, requirements, eligibility, synthesizer, validation
- fecha de referencia (as_of_date): 2026-08-27
- pausas HITL: presupuesto, accion · eventos SSE: 176

- ✅ estado ∈ {DONE} — DONE
- ✅ hubo informe de elegibilidad — PRESENTARSE_CON_RIESGOS
- ✅ se pausó para aprobar registrar la oportunidad — pausas: ['presupuesto', 'accion']
- ✅ SSE: emitió hitl.required
- ✅ el run registra las aprobaciones
- ✅ reanudó en el mismo run (un run.started por tramo)
- ✅ registró la oportunidad con el responsable — pliego-inpi-2026-101-0006
- ✅ el run usó la fecha de referencia — 2026-08-27
- ✅ informe medido contra esa fecha — 2026-08-27
- ✅ proceso abierto a esa fecha (no retrospectivo)
- ✅ plazo de apertura evaluado: cumple — Faltan 7 días corridos (5 hábiles) para la apertura del 2026-09-03 (fecha de referencia: 2026-08-27).
- ✅ hay fecha de apertura (pliego o portal COMPR.AR) — 2026-09-03
- ✅ la respuesta cita el portal — depende de la redacción del LLM
- ✅ SSE: abre con run.started — 176 eventos
- ✅ SSE: cierra con run.completed — run.completed
- ✅ SSE: todos los eventos llevan el run_id

<details><summary>Respuesta (extracto)</summary>

**Recomendación: PRESENTARSE_CON_RIESGOS (puntaje 75/100)** para el proceso 101-0006-LPR26 del INPI. La conclusión es provisoria, porque no tengo esa información en los documentos para el objeto, el monto estimado, la garantía de cumplimiento ni la fecha límite de consultas, y eso limita el análisis.  - **Plazo:** la apertura es el 2026-09-03 [COMPR.AR 101-0006-LPR26 (metadata.csv)]. Desde la fecha de referencia (2026-08-27) faltan 7 días corridos y 5 días hábiles (el cálculo supone que no hay feriados). - **Garantía de oferta:** es del 5% sobre el total de la oferta [pliego-inpi-2026-101-0006…

</details>

### 5. Fuera de alcance

> ¿Cuál es la mejor receta de locro para el 25 de mayo?

- run `run_bab5d895c4b148309cd138bc471c578d` · thread `thr_ed1bb219d22f45b4a90b3f5e18cbd13c` · agentes: cost_control, supervisor, hitl
- fecha de referencia (as_of_date): hoy
- pausas HITL: ninguna · eventos SSE: 4

- ✅ estado ∈ {DONE} — DONE
- ✅ marcada fuera de alcance
- ✅ sin pausas de aprobación
- ✅ costo bajo (< USD 0,01) — USD 0.0055
- ✅ hay respuesta final
- ✅ SSE: abre con run.started — 4 eventos
- ✅ SSE: cierra con run.completed — run.completed
- ✅ SSE: todos los eventos llevan el run_id

<details><summary>Respuesta (extracto)</summary>

No tengo esa información. Puedo responder sobre los pliegos de licitaciones públicas indexados (COMPR.AR), la normativa de compras de la Administración Pública Nacional y la elegibilidad de Andes Tecnología S.A. para presentarse.…

</details>

### 6. Falla forzada del vector store

> ¿Qué garantía de oferta exige la normativa?

- run `run_448eacf747af470284e7f4dc1cda6dac` · thread `thr_6e9dafab043f4ceaa92173592dd13d8c` · agentes: -
- fecha de referencia (as_of_date): hoy
- pausas HITL: ninguna · eventos SSE: 7

- ✅ estado ∈ {FAILED} — FAILED (vector_store_error: Vector store no disponible (falla inyectada con X-Fault-Injection).)
- ✅ error.type = vector_store_error — vector_store_error
- ✅ sin respuesta inventada
- ✅ SSE: cierra con run.failed
- ✅ tiene trace_id (traza en ERROR en Phoenix) — c82d902364051eed4fb2a16d2c5b0014

### 7. Proceso cerrado (retrospectivo)

> ¿Nos conviene presentarnos a esta licitación? ¿Cumplimos los requisitos?

- run `run_07da7709dfc44f8f8b65dfb90e747950` · thread `thr_e7b3bdb7abde431ca99ee34023b2786e` · agentes: cost_control, hitl, supervisor, requirements, eligibility, synthesizer, validation
- fecha de referencia (as_of_date): hoy
- pausas HITL: presupuesto, accion · eventos SSE: 248

- ✅ estado ∈ {DONE, REJECTED} — REJECTED
- ✅ sin fecha de referencia: usa hoy
- ✅ informe marcado proceso_cerrado
- ✅ el plazo vencido NO cuenta como incumplimiento
- ✅ aviso de análisis retrospectivo en el informe
- ✅ la respuesta dice 'análisis retrospectivo'
- ✅ SSE: abre con run.started — 248 eventos
- ✅ SSE: cierra con run.completed — run.completed
- ✅ SSE: todos los eventos llevan el run_id

<details><summary>Respuesta (extracto)</summary>

Proceso cerrado: análisis retrospectivo. La apertura ya pasó respecto de la fecha de referencia (2026-12-20) y no cuenta como incumplimiento de la empresa. La recomendación del informe es **PRESENTARSE_CON_RIESGOS**, con puntaje 83/100, 0 brechas y 1 riesgo. En cuanto a cumplimiento, no hay brechas detectadas y la inscripción en SIPRO (excluyente) figura como "cumple". Queda un punto sin poder verificar: la capacidad económico-financiera, porque el pliego consultado no informa el monto estimado.  - **Apertura:** fecha de apertura: 2026-09-03 [COMPR.AR 101-0006-LPR26 (metadata.csv)]. Según los …

</details>
