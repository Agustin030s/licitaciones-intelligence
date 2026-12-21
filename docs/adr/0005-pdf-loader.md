# ADR 0005 — Loader de PDF: pypdf

- **Estado:** Aceptada (Fase 0)
- **Criterios de la rúbrica:** Entorno y estándares

## Contexto

Los pliegos de COMPR.AR y la normativa son PDFs. Se necesita extraer el texto **por página**, porque cada cita apunta a `[doc_id p.N]` y el visor del frontend abre esa página.

## Decisión

- **`pypdf`** (licencia BSD-3, Python puro, soporta 3.10 a 3.15). `PdfReader.pages[i].extract_text()` por página, ejecutado con `asyncio.to_thread`.
- Un PDF cuyas páginas casi no tienen texto (umbral configurable de caracteres por página) se considera **escaneado**: se saltea con un warning claro y se informa en el resumen de la ingesta. En esta versión no hay OCR.

## Alternativas descartadas

- **PyMuPDF (`fitz`):** extrae mejor y es más rápido, pero tiene licencia **AGPL-3.0**. Distribuirlo dentro de la imagen de un servicio de red obligaría a liberar el código bajo AGPL o a comprar una licencia comercial.
- **pdfplumber / pdfminer.six (MIT):** son buenas alternativas para tablas. Quedan como mejora futura si los pliegos traen tablas complejas.
- **Unstructured / OCR (Tesseract):** dependencias pesadas, fuera del alcance de esta versión.

## Consecuencias

- La calidad de la extracción depende del PDF. La limpieza (`cleaning.py`) compensa los encabezados y pies repetidos, los guiones de corte de línea y la numeración suelta.
- Para mostrar la página en el visor se sirve el texto extraído y, si el archivo original está disponible, el PDF en sí.
