# ADR 0007 — Configuración con pydantic-settings y secretos como `SecretStr`

- **Estado:** Aceptada (Fase 1)
- **Criterios de la rúbrica:** Entorno y estándares, Robustez técnica

## Contexto

En el M6 y el M7 la configuración era un dataclass con helpers `_str()` / `_int()` que parseaban `os.environ` a mano, y las keys se dejaban en el entorno para que los SDKs las leyeran solos. Eso tiene dos problemas:

1. No hay validación: un `MAX_STEPS=abc` explota recién al usarse.
2. `pydantic-settings` lee el `.env` **sin** volcarlo a `os.environ`, así que los SDKs no verían las keys.

## Decisión

- `backend/core/config.py`: una sola clase `Settings(BaseSettings)` con los campos agrupados por sección, tipos estrictos (`Literal`, `PositiveInt`, `HttpUrl`...) y validadores de coherencia entre campos (por ejemplo, el timeout de bloqueo de Redis tiene que ser menor que el `socket_timeout`, y el overlap menor que el tamaño del chunk).
- **Las keys son `SecretStr | None`.** Se muestran como `**********` en `repr`, en los logs y en las trazas, y la fábrica correspondiente se las pasa **explícitamente** al SDK (`api_key=...get_secret_value()`). Ningún otro módulo las lee.
- Si falta la key de un proveedor, se lanza `ConfigError` **al crear el cliente**, no al cargar la configuración. Así los tests y `scripts/ingest.py --dry-run` funcionan sin keys.
- Además, un filtro de logging enmascara cualquier valor con forma de key (`sk-ant-…`, `pa-…`, `pcsk_…`) por si alguno llega a un mensaje.

## Consecuencias

- Se valida al arrancar: una configuración inválida tumba el proceso con un mensaje claro, no un request en producción.
- `.env.example` documenta cada variable. La tabla del README se genera a partir de él.
