# Ejemplos de la API `/datos` de ImpactU

Tres scripts de Python 3 para consultar y descargar datos abiertos de ImpactU. La documentación completa está en `docs/api/datos.mdx`.

## Antes de empezar
- Instala las dependencias: `pip install requests pandas` (`consultar.py` solo necesita `requests`).
- La dirección base de la API va en la variable de entorno `API` (por ejemplo `API=https://api.dev.impactu.colav.co` en desarrollo). Si no la defines, los scripts usan `http://127.0.0.1:8090`.
- No hace falta ninguna clave.

## Scripts
| Script | Qué hace |
|---|---|
| `consultar.py` | Versión de los datos y catálogo; productos de Antioquia 2020–2024 con paginación; conteos por tipo de producto; búsqueda de una institución con `/sugerir` y filtro por su ID con y sin dependencias. |
| `descargar_todo.py` | Lee `/descargas` (la lista de todos los archivos de una consulta: Productos de Medellín 2016–2026 por defecto), baja cada parte una a la vez, comprueba las filas contra la lista y une autores con productos por `work_id`. Opciones: `--ciudad`, `--desde`, `--hasta`, `--sep`, `--salida`, `--tablas`. En frío la lista tarda hasta un minuto. |
| `descargar.py` | Estima y descarga en CSV los productos de Medellín por año y sus tablas relacionadas (autores y afiliaciones de autores), y las une con `pandas` por `work_id`. Opciones: `--desde`, `--hasta`, `--sep punto_y_coma` (para Excel en español), `--salida`. |

```bash
API=https://<servidor-de-la-api> python consultar.py
API=https://<servidor-de-la-api> python descargar.py --desde 2022 --hasta 2023 --sep punto_y_coma
API=https://<servidor-de-la-api> python descargar_todo.py --desde 2023 --hasta 2023 --tablas work_authors
```

## Límites (resumen)
- 120 consultas por minuto por visitante; las respuestas guardadas en la cache no cuentan.
- Páginas de 10, 20, 50 o 100 filas; se pueden recorrer hasta 100.000 filas.
- Descargas CSV: hasta 5.000.000 de filas y 400 MB estimados sin comprimir; las de más de 10.000 filas ocupan un cupo (1 por visitante).
- La API hace esperar las descargas grandes hasta 2 minutos antes de rechazarlas. Si responde 429 o 503, los scripts esperan los segundos de `Retry-After` y reintentan.
- `page` y `max` solo aplican a la lista de filas; las descargas los ignoran.

## Licencia y cómo citar
Datos abiertos bajo CC BY 4.0. Cita así: «ImpactU (CoLaV – Universidad de Antioquia), datos abiertos, fecha de corte <fecha de `/datos/version`>». Las descargas pueden contener datos personales públicos; úsalos con responsabilidad.
