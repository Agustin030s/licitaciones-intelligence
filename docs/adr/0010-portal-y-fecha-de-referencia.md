# ADR 0010 — Datos del portal COMPR.AR como fuente citable y fecha de referencia del análisis

- **Estado:** Aceptada (Fase 5, después del primer smoke test real)
- **Criterios de la rúbrica:** Calidad del RAG y grounding, Robustez técnica, Arquitectura y coherencia

## Contexto

El primer smoke test con LLMs reales mostró dos huecos:

1. **La fecha de apertura no está en los PDF de los pliegos.** COMPR.AR la publica en la ficha del
   proceso ("Fecha y hora acto de apertura"), y el usuario la copió a mano en `metadata.csv`. Hasta
   ahora ese dato solo servía de pista: si no aparecía en el texto del pliego, se descartaba y el
   control "presentar antes de la apertura" quedaba siempre *sin datos*. Con el monto pasa algo
   parecido: `monto_estimado` está vacío y `monto_adjudicado` sí tiene datos, pero es otra cosa.
2. **Las 12 licitaciones del corpus ya cerraron** (aperturas de 2024 a 2026). Al medir los plazos
   contra la fecha real, "días hasta la apertura" daba negativo en todas. Eso las convertía en
   NO_PRESENTARSE por "plazo vencido": un incumplimiento que no depende de la empresa y que tapa el
   resto del análisis.

## Decisión

### 1. Fuente "portal", con su propia cita

- **Modelo:** `DatoPortal` (en `domain/licitacion.py`) guarda el campo, el valor **tal cual figura
  en la celda del CSV** y el número de proceso.
- **Cita:** se escribe `[COMPR.AR <proceso> (metadata.csv)]`, por ejemplo
  `[COMPR.AR 81-0014-LPU25 (metadata.csv)]`.
- **Quién lo agrega:** solo el código (`aplicar_portal` en el agente de requisitos), nunca el LLM.
  Se hace **después** de verificar lo extraído contra el texto del pliego.

### 2. Precedencia: pliego > portal > LLM

| Situación | Resultado |
|---|---|
| El pliego trae el dato | Se usa el del pliego. |
| El pliego y el portal no coinciden | Manda el pliego; el conflicto queda en `contributions` (`data.conflictos_portal`). |
| El pliego no lo trae y el portal sí | Se usa el del portal, con su cita, y sale de `campos_faltantes`. |
| Texto del LLM | Nunca prevalece sobre ninguno de los dos. |

### 3. Validación exacta contra el CSV

`reglas_portal` (en `agents/validation.py`) controla cuatro cosas:

- **Cada `DatoPortal`** guardado es idéntico al valor que se recalcula desde `metadata.csv`:
  - la fecha, en ISO;
  - los montos, con dos decimales.
- **Cada cita al portal** en la respuesta debe acompañar un valor del portal. Se mira solo el tramo
  entre la cita anterior y esta.
  - Las fechas se reconocen en formato ISO, `dd/mm/aaaa` o "3 de septiembre de 2026".
  - Una fecha o un monto distinto del CSV, aunque sea por un centavo, **rechaza** la respuesta.
- **El número de proceso citado** tiene que tener datos del portal en este análisis.
- **Si el proceso cerró**, la respuesta debe decir "análisis retrospectivo" (ver punto 5).

### 4. El monto adjudicado nunca es el monto estimado

- `monto_adjudicado` entra **solo** como `DatoPortal` de referencia.
- No completa `monto_estimado_ars` ni alimenta los cálculos de garantía o de capacidad financiera.
- Si la respuesta lo menciona, debe rotularlo literalmente **"monto adjudicado (referencia
  histórica)"**; si no, la validación la rechaza.
- `monto_estimado` sigue saliendo del pliego. Solo cuando el pliego no lo trae se usa el del portal.

### 5. Fecha de referencia del análisis (`as_of_date`)

- **Dónde se define:**
  - `POST /threads/{id}/runs` acepta `as_of_date` (opcional, AAAA-MM-DD; por defecto, hoy);
  - se guarda en el run y en el estado del grafo.
- **Dónde se usa:**
  - todo cálculo de fechas de la elegibilidad: días a la apertura, vigencia de certificaciones y
    ventana de antecedentes;
  - la herramienta `dias_hasta`, que también acepta `as_of_date`. El código descarta una llamada del
    LLM con otra fecha de referencia.
- **Si la apertura es anterior a la fecha de referencia, el proceso está cerrado:**
  - el plazo **no** entra como evaluación, ni en el puntaje ni en las brechas;
  - el informe marca `proceso_cerrado=true`, guarda `fecha_referencia` y agrega el aviso
    "Proceso cerrado: análisis retrospectivo" en `avisos`, un campo que no cambia la recomendación;
  - el sintetizador empieza la respuesta con esa frase, y la validación lo exige.
- **Cada run trae su propia fecha.** Una repregunta sin `as_of_date` usa hoy y no hereda la del turno
  anterior: así una conversación no queda anclada a una fecha vieja sin que nadie lo pida.
- **Demo y smoke test:** usan `as_of_date = apertura − 7 días` (de `metadata.csv`). Así se ve el
  análisis completo, tal como habría sido una semana antes de la apertura.
  - El caso 7 del smoke test corre **sin** fecha de referencia y verifica el análisis retrospectivo.

## Alternativas descartadas

- **Copiar la fecha del portal como si fuera del pliego.** Mezcla fuentes: la cita apuntaría a una
  página que no la contiene, y el validador de citas (con razón) la rechazaría.
- **Usar el monto adjudicado como estimado.** Es el precio que ganó, no el presupuesto oficial:
  calcular garantías o capacidad financiera con él sería un error de concepto presentado con
  precisión al centavo.
- **Ignorar el plazo cuando ya pasó.** Esconde un hecho relevante. Se informa, pero sin castigar a la
  empresa.
- **Mover el "hoy" del proceso con una variable de entorno.** Es global a todos los runs y no queda
  registrado en cada uno. `as_of_date` viaja con el run y aparece en el informe y en la traza.

## Consecuencias

- **Más análisis completos:** "presentar antes de la apertura" deja de quedar *sin datos* en las 12
  licitaciones (el portal trae las 12 fechas).
- **Doble verificación de los datos del portal:** el validador rechaza cualquier divergencia con el
  CSV. Si el CSV tiene un error de tipeo, el sistema lo repite fielmente; corregirlo es tarea del
  usuario, que es quien mantiene `metadata.csv`.
- **Contrato del frontend (Fase 6):** el campo de fecha de referencia es opcional, y en la demo se
  completa con "apertura − 7 días".
