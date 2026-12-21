# ADR 0008 — RAG: corpus normativo y modo de recuperación por defecto

- **Estado:** Aceptada (Fase 2). Parte 1: qué se indexa. Parte 2: cómo se recupera.
- **Criterios de la rúbrica:** RAG avanzado (calidad del corpus, recuperación)

## Contexto

La normativa llega en un solo PDF: el **Compendio Normativo de la ONC (octubre 2023)**, de 988 páginas y unas 40 normas. El sistema necesita sobre todo dos de ellas: el Reglamento (Decreto 1030/2016), que fija garantías, plazos, impugnaciones y causales de desestimación, y el Pliego Único de Bases y Condiciones Generales (PUByCG), que rige todos los pliegos particulares.

Indexar el compendio entero tiene tres problemas, medidos con `scripts/ingest.py --dry-run`:

1. **Ruido.** El 80 % de las páginas son comunicaciones operativas de la ONC (pasajes aéreos, combustible, agua potable, pago de haberes), acuerdos marco y normas modificatorias ya incorporadas a los textos actualizados. Esos chunks compiten en BM25 y en la búsqueda vectorial con los artículos que importan.
2. **Duplicados.** El PUByCG aparece dos veces: como Disposición ONC 63/2016 "texto actualizado" (págs. 172-210) y como Texto Ordenado a julio de 2023 (págs. 211-247). Con las dos versiones indexadas, cada pregunta sobre garantías trae dos copias casi idénticas del mismo artículo, que ocupan 2 de los 5 lugares del top-k.
3. **Costo.** El compendio entero suma 552 mil tokens (1.872 chunks); la selección, 74 mil (300 chunks).

## Decisión

Se indexan **rangos de páginas** declarados en `data/raw/normativa/secciones.csv`, que forma parte del repositorio. Los rangos se tomaron del índice impreso del compendio (págs. 2-17), cuya numeración coincide con la del PDF. Las citas conservan la numeración original: `[compendio-onc-2023 p.86]` abre la página 86 del PDF.

| Norma | Páginas | ¿Se indexa? | Motivo |
|---|---|---|---|
| Decreto 1023/2001 | 19-43 | **Sí** | Régimen que el 1030 reglamenta; el art. 28 (quiénes no pueden contratar) lo citan el Reglamento y los pliegos, y lo necesita el agente de elegibilidad. |
| Decreto 1030/2016 | 44-106 | **Sí** | Reglamento del régimen: núcleo del corpus. |
| Disposición ONC 62/2016 | 107-171 | No | Manual de Procedimiento: trámite *interno* de los organismos (comisiones, expedientes). No cambia qué tiene que presentar un oferente. |
| Disposición ONC 63/2016 | 172-210 | No | Versión anterior del PUByCG: duplica al T.O. 2023. Su anexo de "requisitos mínimos de los pliegos particulares" se dirige a quien redacta el pliego, no a quien se presenta. |
| PUByCG (T.O. 2023) | 211-247 | **Sí** | Pliego Único vigente: formas de garantía, impugnaciones, penalidades, cesión. |
| Disposición ONC 64/2016 (SIPRO) | 248-257 | No | Trámite de inscripción en el registro de proveedores; el perfil de la empresa ya declara la inscripción. |
| RG AFIP 4164/2017 | 666-670 | **Sí** | Habilidad para contratar (deuda tributaria y previsional): la usa el agente de elegibilidad. |
| Resto (comunicaciones, acuerdos marco, normas modificatorias, regímenes especiales) | — | No | Ruido operativo, o texto ya incorporado a las versiones actualizadas. |

Además:

- Cada chunk de la normativa empieza con `[nombre de la norma]` y guarda `norma` como metadato filtrable. El compendio tiene un ARTÍCULO 78 en el Decreto 1030 y otro distinto en el PUByCG: sin el prefijo, ni BM25 ni los embeddings podrían distinguirlos.
- Una sección no continúa a través de un salto de rango (por ejemplo, de la p. 247 a la 666).
- Un documento sin filas en `secciones.csv` se indexa completo. Dos rangos incluidos que se superponen son un error de configuración.

## Alternativas descartadas

- **Indexar todo y filtrar en la consulta:** no resuelve los duplicados ni el costo, y obliga al agente a saber de antemano en qué norma buscar.
- **Detectar las secciones automáticamente desde el índice impreso:** frágil (entradas de varias líneas, numeración con puntos de relleno) y difícil de revisar. Un CSV de siete filas se audita a simple vista.
- **Recortar el PDF en archivos separados por norma:** cambia la numeración de páginas, y las citas dejarían de coincidir con el PDF oficial.

## Consecuencias

- Una pregunta sobre una norma excluida (por ejemplo, el Manual de Procedimiento) no encuentra contexto, y el agente debe decir que no tiene la fuente. Para sumar una norma basta con poner `incluir=si` y correr la ingesta, que es incremental.
- Si la ONC publica un compendio nuevo, los rangos se revisan contra su índice. `--dry-run` muestra páginas, chunks y tokens por rango antes de embeber nada.

---

## Parte 2 — Modo de recuperación por defecto

### Contexto

El RAG ofrece cuatro modos de búsqueda: `bm25`, `vector`, `hybrid` (fusión RRF de los dos) e `hybrid_rerank` (los 20 mejores candidatos del híbrido, `RERANK_CANDIDATES`, pasan por el reranker de Voyage, que devuelve 5). El reranker es `rerank-3`, el modelo recomendado en la documentación vigente de Voyage (docs.voyageai.com/docs/reranker, consultada el 2026-12-19): 32k tokens de contexto, configurable con `RERANK_MODEL`.

**Regla acordada antes de medir:** `hybrid_rerank` queda por defecto solo si mejora Recall@5 y MRR sin empeorar ninguna métrica (Hit, Recall, Precision y MRR, en total y por tipo de pregunta). Si no, queda `vector` y BM25 se ofrece como herramienta aparte. No se ajustan pesos contra el golden set: con 12 preguntas, cualquier ajuste mediría el ajuste y no el sistema.

### Resultados (golden set v1: 12 preguntas, 6 exactas y 6 paráfrasis; k = 5; la página es la unidad de acierto)

| Modo | Recall@5 | Precision@5 | MRR | MRR exactas | MRR paráfrasis | Latencia por búsqueda |
|---|---|---|---|---|---|---|
| bm25 | 0,375 | 0,100 | 0,243 | 0,486 | 0,000 | ~10 ms |
| **vector** | **0,875** | **0,267** | 0,690 | 0,756 | **0,625** | ~0,4 s |
| hybrid | 0,583 | 0,167 | 0,354 | 0,625 | 0,083 | ~0,5 s |
| hybrid_rerank | 0,875 | 0,267 | **0,750** | **0,917** | 0,583 | ~1,0 s |

El detalle por pregunta está en `docs/eval_results.md`, que regenera `scripts/evaluate_rag.py`.

### Por qué el híbrido sin reranker rinde menos que el vectorial

La fusión RRF (c = 60, 20 candidatos por lista) premia a un chunk que aparece **en las dos listas** más que al **primer puesto de una sola**: el puesto 1 de una lista aporta 0,5/61 ≈ 0,0082, y un chunk en el puesto 20 de ambas, 2 × 0,5/80 = 0,0125. En las paráfrasis BM25 no encuentra la página correcta (Recall 0) y devuelve ruido temático. Por ejemplo, para "¿puedo constituir la garantía con una póliza de seguro de caución?" trae cláusulas de garantía de los 12 pliegos, que también aparecen más abajo en la lista vectorial. Ese ruido suma en las dos listas: la p.238 del compendio, primera en el vectorial y ausente de BM25, queda con 0,0082, y cinco cláusulas de pliegos la superan con 0,0145 a 0,0151. En las preguntas exactas, en cambio, el híbrido iguala al vectorial en recall. Fusionar sirve cuando los dos recuperadores aportan señal; con una sola fuente de señal, la fusión la diluye.

### Por qué el híbrido + reranker tampoco queda por defecto

- **Recupera el recall que el RRF perdía** (0,583 → 0,875), pero **no supera al vectorial** (0,875 en los dos). La única pregunta que fallan ambos (q08, "seniority" en un pliego del Ministerio de Seguridad) tiene la respuesta en una tabla larga de perfiles; ese chunk queda en el puesto 16 del vectorial y no llega a los 20 candidatos que recibe el reranker.
- **Sube el MRR total** (0,690 → 0,750), sobre todo en las exactas (0,756 → 0,917: pone primero el art. 66 en q04 y la p.4 en q10). Pero **baja el MRR de las paráfrasis** (0,625 → 0,583): en q03 y q05 la página correcta pasa del puesto 1 al 2.
- **Duplica la latencia** (~1 s contra ~0,4 s por búsqueda) y agrega una llamada facturable por búsqueda.

No cumple la regla en dos puntos: no mejora el Recall@5 y empeora el MRR de las paráfrasis.

### Decisión

- **`RETRIEVAL_MODE=vector` por defecto.** Es el mejor o empata en todas las métricas salvo el MRR, y es el más rápido de los modos con buen recall.
- **BM25 queda como herramienta aparte para referencias exactas** ("art. 78", "IF-2023-…", un número de proceso). En la Fase 3, los agentes tendrán una búsqueda general (vectorial) y una búsqueda literal (BM25) con descripciones distintas, para que el modelo elija según la consulta.
- **`hybrid` y `hybrid_rerank` siguen disponibles y medidos** (`RETRIEVAL_MODE` en el `.env`). Si el golden set crece y `hybrid_rerank` cumple la regla, se cambia la configuración sin tocar código.

### Consecuencias

- Las paráfrasis dependen de los embeddings: cambiar `EMBEDDING_MODEL` obliga a reindexar y a volver a evaluar.
- La ganancia del reranker en las exactas (MRR 0,917) la cubre la herramienta BM25 cuando la consulta trae la referencia literal.
- Las conclusiones valen para 12 preguntas: una pregunta mueve el Recall@5 en 0,083. Antes de la entrega conviene ampliar el golden set y repetir la medición con la misma regla.
