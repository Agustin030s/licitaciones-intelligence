# Resultados de la prueba de carga

Generado por `scripts/load_test.py` el 2026-12-20 18:59:17 -0300: **5 runs concurrentes**, WORKER_CONCURRENCY=0: los runs los ejecuta el servicio `worker`. Phoenix: proyecto `licitaciones-intelligence`, entre 2026-12-20 18:59:17 -0300 y 2026-12-20 19:02:54 -0300.

| Métrica | Valor |
|---|---|
| Latencia p50 / p95 (de punta a punta, con la espera de aprobación) | 107.1 s / 195.438 s |
| Latencia p50 / p95 (sin la espera humana) | 107.1 s / 193.734 s |
| Costo total / promedio por run | USD 0.3169 / USD 0.0634 |
| `/health` durante la carga (p50 / p95 / máx) | 20.5 / 25.8 / 48.9 ms (410 muestras, 0 fallidas) |
| Estados finales | {'DONE': 5} |

| # | Estado | Total (s) | Espera HITL (s) | Sin espera (s) | Costo (USD) | Pausas | Consulta |
|---|---|---:|---:|---:|---:|---|---|
| 1 | DONE | 46.75 | 0.0 | 46.75 | 0.0395 | - | ¿Qué garantía de mantenimiento de oferta exige el Decreto 1030/2016 y  |
| 2 | DONE | 70.92 | 0.0 | 70.92 | 0.0822 | - | ¿Qué penalidades aplica el INPI si no se cumplen los niveles de servic |
| 3 | DONE | 111.07 | 0.0 | 111.07 | 0.0455 | - | ¿Cuántas licencias pide la Fuerza Aérea y cuál es el plazo de entrega? |
| 4 | DONE | 216.53 | 2.13 | 214.4 | 0.0809 | presupuesto, accion | ¿Nos conviene presentarnos a esta licitación? ¿Cumplimos los requisito |
| 5 | DONE | 107.1 | 0.0 | 107.1 | 0.0688 | - | Compará los criterios de evaluación de pliego-incucai-2026-67-0008 y p |

**Cómo leerlo:** si el event loop se bloqueara (una llamada síncrona dentro de un `async def`), `/health` tardaría lo mismo que un run. Con decenas de milisegundos mientras corren 5 runs, la API sigue atendiendo: los runs los ejecutan los workers y todo el I/O es asíncrono.
