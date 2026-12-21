# ADR 0002 — Checkpointer: AsyncRedisSaver sobre `redis:8`

- **Estado:** Aceptada (Fase 0, con la confirmación del usuario sobre la imagen de Redis)
- **Criterios de la rúbrica:** Persistencia y observabilidad, Robustez técnica

## Contexto

Las conversaciones (`thread_id`) y los runs pausados por HITL tienen que **sobrevivir a un reinicio** de la API y del worker. Redis ya está en el sistema para la cola, el estado de los runs y los eventos. Así que guardar ahí también los checkpoints evita sumar otra base de datos.

`langgraph-checkpoint-redis` (`AsyncRedisSaver`) necesita los módulos **RedisJSON** y **RediSearch**. Hay dos imágenes que los traen:

- `redis/redis-stack-server`: Redis 7 con los módulos como extensiones;
- `redis:8`: desde Redis 8, JSON y Search (Query Engine) vienen incluidos en el núcleo.

## Decisión

1. **Imagen `redis:8`**, igual que en el M7 (decisión confirmada por el usuario). Es la línea de Redis con soporte vigente, y la consigna lo que exige son los módulos, no una imagen en particular.
2. Se arranca con `--appendonly yes` y un volumen. Así la cola, los runs y los checkpoints persisten en disco.
3. **`GET /health` verifica los módulos.** Ejecuta `MODULE LIST` y, si el comando está restringido (como en algunos Redis gestionados), usa una prueba funcional: `JSON.SET` / `JSON.GET` sobre una clave temporal y `FT._LIST`. Si falta un módulo, el componente `redis_modules` queda en `down` con un mensaje accionable: *"Falta RedisJSON/RediSearch: usá la imagen redis:8 o redis/redis-stack-server"*. La API responde 503 en `/ready`.
4. El serializador es `JsonPlusRedisSerializer` con una **allowlist** de los artefactos Pydantic del estado. Lo aprendí en el M7: el serializador JSON por defecto no reconstruye clases propias, y al reanudar un run los artefactos volvían como `dict`.
5. TTL de los checkpoints igual al de los runs, con `refresh_on_read`.
6. **Fallback configurable** `CHECKPOINTER=sqlite` → `AsyncSqliteSaver` (archivo local), para desarrollar sin Redis con módulos. `CHECKPOINTER=memory` queda solo para los tests.

## Alternativas descartadas

- **`redis/redis-stack-server`:** funciona, pero es la línea anterior (Redis 7) y ya no es necesaria.
- **Postgres (`AsyncPostgresSaver`):** suma un servicio más y no aporta nada a la rúbrica.
- **Solo SQLite:** no se comparte entre contenedores (la API y el worker en procesos distintos).

## Consecuencias

- Un Redis gestionado sin los módulos (por ejemplo, Redis Cloud en el plan gratuito sin Search) deja el checkpointer inutilizable. `/health` lo informa y el README documenta cómo usar el fallback a SQLite.
- La persistencia se demuestra con un test que cierra y vuelve a abrir el checkpointer sobre el mismo almacenamiento, y en el README con un `docker compose restart api worker` en medio de un run pausado.
