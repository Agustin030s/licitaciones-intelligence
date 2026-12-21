# Evaluación de la recuperación (RAG)

_Generado por `scripts/evaluate_rag.py` el 2026-12-19 22:50 UTC._

## Configuración

- Golden set: `data\eval\golden_set.json` (v1, 12 preguntas: 6 exactas, 6 paráfrasis).
- k = 5. Unidad de acierto: la página (`doc_id p.N`).
- Embeddings: voyage-4. Chunks de 600 tokens con 80 de solapamiento.
- Cada recuperador trae 20 candidatos. Híbrido: RRF (c=60) con pesos bm25/vector = (0.5, 0.5). Híbrido + reranker: los 20 mejores de la fusión pasan por `rerank-3` (Voyage), que devuelve 5.

## Resumen

| Modo | Hit@5 | Recall@5 | Precision@5 | MRR | Latencia promedio por búsqueda |
|---|---|---|---|---|---|
| bm25 | 0.417 | 0.375 | 0.100 | 0.243 | 7 ms |
| vector | 0.917 | 0.875 | 0.267 | 0.690 | 419 ms |
| hybrid | 0.583 | 0.583 | 0.167 | 0.354 | 547 ms |
| hybrid_rerank | 0.917 | 0.875 | 0.267 | 0.750 | 982 ms |

### Por tipo de pregunta

| Modo | Tipo | Hit@5 | Recall@5 | Precision@5 | MRR |
|---|---|---|---|---|---|
| bm25 | exacta | 0.833 | 0.750 | 0.200 | 0.486 |
| bm25 | parafrasis | 0.000 | 0.000 | 0.000 | 0.000 |
| vector | exacta | 1.000 | 1.000 | 0.267 | 0.756 |
| vector | parafrasis | 0.833 | 0.750 | 0.267 | 0.625 |
| hybrid | exacta | 1.000 | 1.000 | 0.267 | 0.625 |
| hybrid | parafrasis | 0.167 | 0.167 | 0.067 | 0.083 |
| hybrid_rerank | exacta | 1.000 | 1.000 | 0.267 | 0.917 |
| hybrid_rerank | parafrasis | 0.833 | 0.750 | 0.267 | 0.583 |

## Decisión: modo de recuperación por defecto

Regla acordada antes de medir: `hybrid_rerank` queda por defecto solo si **mejora Recall@5 y MRR** y **no empeora ninguna métrica** (Hit, Recall, Precision y MRR, en total y por tipo de pregunta) respecto del mejor de los otros modos. Si no, queda el vectorial, y BM25 se ofrece aparte como herramienta para referencias exactas. No se ajustan pesos ni parámetros contra este golden set.

**Resultado: `RETRIEVAL_MODE=vector`** (no mejora Recall@5 y MRR; empeora: rr/parafrasis).

**Por qué el híbrido sin reranker rinde menos que el vectorial.** La fusión RRF (c=60, 20 candidatos por lista) premia a un chunk que aparece en las dos listas más que al primer puesto de una sola: el puesto 1 de una lista aporta 0,5/61 ≈ 0,0082, y un chunk en el puesto 20 de ambas, 2 × 0,5/80 = 0,0125. En las paráfrasis BM25 no encuentra la página correcta y devuelve ruido temático (cláusulas de garantía de los 12 pliegos) que también aparece más abajo en la lista vectorial: ese ruido suma en las dos y desplaza al acierto del vectorial. Ver el análisis completo en `docs/adr/0008-corpus-normativo.md`.

- **Hit@k**: la pregunta tiene al menos una página correcta en el top-k.
- **Recall@k**: proporción de las páginas relevantes que aparecen en el top-k.
- **Precision@k**: chunks del top-k que vienen de una página relevante, dividido k.
- **MRR**: promedio de 1/posición de la primera página correcta.

## Detalle por pregunta

Posición de la primera página correcta en el top-k (— = no apareció).

| Pregunta | Tipo | bm25 | vector | hybrid | hybrid_rerank |
|---|---|---|---|---|---|
| q01: ¿Qué porcentaje de garantía de mantenimiento de oferta exige el artículo 78 del Decreto... | exacta | 4 | 1 | 2 | 1 |
| q02: Si no estoy de acuerdo con cómo evaluaron las ofertas, ¿cuántos días tengo para present... | parafrasis | — | 1 | 2 | 1 |
| q03: ¿Puedo constituir la garantía con una póliza de seguro de caución en vez de depositar d... | parafrasis | — | 1 | — | 2 |
| q04: ¿Cuáles son las causales de desestimación no subsanables de una oferta? | exacta | 3 | 3 | 2 | 1 |
| q05: ¿Puedo pasarle el contrato a otra empresa o tercerizar parte del trabajo después de ganar? | parafrasis | — | 1 | — | 2 |
| q06: ¿Qué multa aplica el INPI si el servicio de mantenimiento de software no alcanza los ni... | exacta | 1 | 1 | 1 | 1 |
| q07: ¿Cómo se combinan el puntaje técnico y el económico en la reingeniería del SINTRA del I... | exacta | 1 | 1 | 1 | 1 |
| q08: ¿Qué seniority piden para los programadores en la provisión de horas de desarrollo del ... | parafrasis | — | — | — | — |
| q09: ¿Hay que ir a conocer las instalaciones antes de cotizar el mantenimiento de telecomuni... | parafrasis | — | 2 | — | 2 |
| q10: ¿Cuántos años de experiencia debe acreditar el personal propuesto para el Sistema de Re... | exacta | — | 5 | 4 | 2 |
| q11: ¿Cuántas licencias de antivirus ESET Endpoint Protection pide la Fuerza Aérea? | exacta | 3 | 1 | 2 | 1 |
| q12: ¿Con qué criterio elige ANSES la oferta ganadora para la suscripción del escáner de vul... | parafrasis | — | 4 | — | 1 |

## Páginas esperadas y evidencia

- **q01** (exacta): ¿Qué porcentaje de garantía de mantenimiento de oferta exige el artículo 78 del Decreto 1030/2016?
  - `compendio-onc-2023 p.86`: «CINCO POR CIENTO (5%) del monto total de la oferta»
  - Respuesta esperada: Cinco por ciento (5%) del monto total de la oferta (art. 78 inc. a).
- **q02** (parafrasis): Si no estoy de acuerdo con cómo evaluaron las ofertas, ¿cuántos días tengo para presentar un reclamo?
  - `compendio-onc-2023 p.84`: «impugnar el dictamen de evaluación dentro de los TRES (3) días de su comunicación»
  - `compendio-onc-2023 p.233`: «impugnar el dictamen de evaluación dentro de los TRES (3) días de su comunicación»
  - Respuesta esperada: Tres (3) días desde la comunicación del dictamen de evaluación, previa garantía de impugnación (Decreto 1030 art. 73; PUByCG art. 31).
- **q03** (parafrasis): ¿Puedo constituir la garantía con una póliza de seguro de caución en vez de depositar dinero?
  - `compendio-onc-2023 p.238`: «pólizas electrónicas de seguro de caución»
  - `compendio-onc-2023 p.237`: «FORMAS DE GARANTÍA»
  - Respuesta esperada: Sí: el art. 39 del PUByCG admite pólizas electrónicas de seguro de caución, entre otras formas (efectivo, cheque certificado, títulos públicos, aval bancario, pagarés).
- **q04** (exacta): ¿Cuáles son las causales de desestimación no subsanables de una oferta?
  - `compendio-onc-2023 p.79`: «CAUSALES DE DESESTIMACIÓN NO SUBSANABLES»
  - `compendio-onc-2023 p.80`: «Si contuviera condicionamientos»
  - Respuesta esperada: Art. 66 del Decreto 1030/2016: documentación falsa, oferentes no habilitados (art. 28 Dto. 1023/01), inelegibles, entre otras.
- **q05** (parafrasis): ¿Puedo pasarle el contrato a otra empresa o tercerizar parte del trabajo después de ganar?
  - `compendio-onc-2023 p.245`: «Queda prohibida la sub contratación o cesión del contrato»
  - Respuesta esperada: No sin autorización previa y fundada de la autoridad que adjudicó; el cedente sigue obligado solidariamente (PUByCG art. 51).
- **q06** (exacta): ¿Qué multa aplica el INPI si el servicio de mantenimiento de software no alcanza los niveles mínimos de disponibilidad?
  - `pliego-inpi-2026-101-0006 p.12`: «multa del DOS POR CIENTO (2%) del valor mensual del contrato»
  - Respuesta esperada: Dos por ciento (2%) del valor mensual del contrato por cada evento (art. 21 inc. b).
- **q07** (exacta): ¿Cómo se combinan el puntaje técnico y el económico en la reingeniería del SINTRA del INCUCAI?
  - `pliego-incucai-2026-67-0008 p.38`: «PTP = (PT × 0,60) + (PE × 0,40)»
  - Respuesta esperada: PTP = PT × 0,60 + PE × 0,40; el PE es inversamente proporcional al precio.
- **q08** (parafrasis): ¿Qué seniority piden para los programadores en la provisión de horas de desarrollo del Ministerio de Seguridad?
  - `pliego-minseguridad-2024-347-0015 p.12`: «SENIOR (antigüedad superior a los 4 años)»
  - Respuesta esperada: Nivel SENIOR (más de 4 años de antigüedad) en todos los perfiles.
- **q09** (parafrasis): ¿Hay que ir a conocer las instalaciones antes de cotizar el mantenimiento de telecomunicaciones de la Armada?
  - `pliego-armada-2026-38-0333 p.4`: «resulta imprescindible que los oferentes visiten el lugar de ejecución»
  - `pliego-armada-2026-38-0333 p.41`: «Los oferentes deberán visitar todos los lugares»
  - Respuesta esperada: Sí, se exige visita con Certificado de Visita (Anexo III), o en su defecto una declaración jurada.
- **q10** (exacta): ¿Cuántos años de experiencia debe acreditar el personal propuesto para el Sistema de Registro Único de Audiencias de Gestión de Intereses?
  - `pliego-mininterior-2025-81-0014 p.4`: «Acreditar CINCO (5) años de experiencia comprobable»
  - Respuesta esperada: Cinco (5) años de experiencia comprobable y al menos tres (3) proyectos de alcance similar por profesional.
- **q11** (exacta): ¿Cuántas licencias de antivirus ESET Endpoint Protection pide la Fuerza Aérea?
  - `pliego-faa-2025-40-14-0156 p.26`: «Total de Licencias: 4500»
  - Respuesta esperada: 4500 licencias (104 para servidores y 4396 para estaciones cliente).
- **q12** (parafrasis): ¿Con qué criterio elige ANSES la oferta ganadora para la suscripción del escáner de vulnerabilidades web?
  - `pliego-anses-2025-63-0003 p.14`: «La recomendación de adjudicación recaerá sobre la oferta más conveniente»
  - Respuesta esperada: La oferta más conveniente según precio, calidad, idoneidad del oferente y demás condiciones (art. 8 del pliego, art. 15 Dto. 1023/01).
