# Fixtures de prueba

Textos **de prueba**, escritos para los tests: imitan la estructura de un pliego de COMPR.AR y de un reglamento (encabezados y pies repetidos, cláusulas, artículos, cortes de palabra). No son documentos oficiales ni citas textuales de normas reales. Las páginas se separan con form feed (\f).

`tiktoken/` es la excepción: contiene el vocabulario oficial `cl100k_base` de tiktoken (el nombre del archivo es
el que usa su caché). Está acá para que los tests de chunking corran sin internet; `conftest.py` apunta
`TIKTOKEN_CACHE_DIR` a esa carpeta y tiktoken verifica el SHA-256 del archivo al cargarlo.
