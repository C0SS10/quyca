"""Public, read-only table viewer over the relational mirror in ClickHouse."""

import re

from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError
from flask import Blueprint, Response, current_app, g, jsonify, request
from sentry_sdk import capture_exception
from werkzeug.exceptions import HTTPException

from quyca.api.helpers import CSV_CONTENT_TYPE, file_response
from quyca.config import settings
from quyca.exceptions import DatosException
from quyca.security import datos_rate_limiter
from quyca.services import datos_service
from quyca.services.datos_download_service import Download
from quyca.services.datos_service import LIMIT_MESSAGE

datos_router = Blueprint("datos_router", __name__)

# ClickHouse error codes: the query hit a time, memory or size limit / the visitor used up the quota.
HEAVY_QUERY_CODES = {158, 159, 160, 241, 307, 396}
QUOTA_CODES = {201}  # the quota of the visitor in ClickHouse: a limit per visitor, like the one of quyca
BUSY_CODES = {202}  # TOO_MANY_SIMULTANEOUS_QUERIES: the service is busy, not the visitor over a limit
BUSY_RETRY_S = 5
CODE_RE = re.compile(r"\bCode:\s*(\d+)")


def _error(message: str, tipo: str, status: int, extra: dict | None = None) -> tuple[Response, int]:
    return jsonify({"error": message, "tipo": tipo, **(extra or {})}), status


def _limited(retry_after: int) -> tuple[Response, int]:
    response, status = _error(LIMIT_MESSAGE, "limite", 429)
    response.headers["Retry-After"] = str(retry_after)
    return response, status


PAGING_PARAMS = {"page", "max"}


def _args(paging: bool = False) -> dict[str, list[str]]:
    """The query string without the parameters that are only of the interface of the viewer (D-068): they never reach
    the validator, the cache key or the name of the file. `page` and `max` belong to the list of rows only: the page of
    downloads and the CSV take the filters, `sort` and `fields` of the view and ignore the paging it carries (B44)."""
    ignored = {name.strip() for name in settings.DATOS_UI_PARAMS.split(",") if name.strip()}
    if not paging:
        ignored |= PAGING_PARAMS
    return {name: values for name, values in request.args.to_dict(flat=False).items() if name not in ignored}


@datos_router.before_request
def require_service() -> tuple[Response, int] | None:
    if not settings.KAHI_CH_HOST:
        return _error("El visor de datos no está configurado.", "servidor", 503)
    g.visitor = datos_rate_limiter.get_visitor_ip(
        request.remote_addr or "", request.headers.get("X-Forwarded-For"), settings.TRUSTED_PROXIES
    )
    return None


@datos_router.errorhandler(DatosException)
def handle_datos_error(error: DatosException) -> tuple[Response, int]:
    response, status = _error(str(error), error.tipo, error.status, error.extra)
    if error.retry_after:
        response.headers["Retry-After"] = str(error.retry_after)
    return response, status


@datos_router.errorhandler(Exception)
def handle_unexpected_error(error: Exception) -> HTTPException | tuple[Response, int]:
    if isinstance(error, HTTPException):
        return error
    if isinstance(error, DatabaseError):
        match = CODE_RE.search(str(error))
        code = getattr(error, "code", None) or (int(match.group(1)) if match else None)
        if code in HEAVY_QUERY_CODES:
            return _error("La consulta es demasiado pesada. Pide menos columnas o filtra más.", "pesada", 503)
        if code in BUSY_CODES:
            response, status = _error("El servicio está ocupado. Intenta de nuevo en unos segundos.", "servidor", 503)
            response.headers["Retry-After"] = str(BUSY_RETRY_S)
            return response, status
        if code in QUOTA_CODES:
            return _limited(60)
    current_app.logger.exception(error)
    capture_exception(error)
    if isinstance(error, OperationalError):
        return _error("El servicio de datos no está disponible.", "servidor", 503)
    return _error("Error interno del servidor.", "servidor", 500)


@datos_router.route("/version", methods=["GET"])
def get_version() -> Response:
    return jsonify(datos_service.get_version(g.visitor))


@datos_router.route("/catalogo", methods=["GET"])
def get_catalog() -> Response:
    return jsonify(datos_service.get_viewer_catalog())


@datos_router.route("/<theme_id>", methods=["GET"])
def get_rows(theme_id: str) -> Response:
    return jsonify(datos_service.get_rows(theme_id, _args(paging=True), g.visitor))


@datos_router.route("/<theme_id>/sugerir", methods=["GET"])
def get_suggestions(theme_id: str) -> Response:
    return jsonify(datos_service.get_suggestions(theme_id, _args(), g.visitor))


@datos_router.route("/<theme_id>/conteos", methods=["GET"])
def get_counts(theme_id: str) -> Response:
    return jsonify(datos_service.get_counts(theme_id, _args(), g.visitor))


@datos_router.route("/<theme_id>/csv", methods=["GET"])
def get_csv(theme_id: str) -> Response:
    compressed = bool(request.accept_encodings["gzip"])
    content, filename = datos_service.get_csv(theme_id, _args(), g.visitor, compressed)
    response = file_response(content, filename, CSV_CONTENT_TYPE)
    if isinstance(content, Download):
        response.call_on_close(content.close)
        response.headers["X-Accel-Buffering"] = "no"  # nginx passes the parts as they come
        response.headers["Vary"] = "Accept-Encoding"
        if compressed:
            response.headers["Content-Encoding"] = "gzip"
    return response


@datos_router.route("/<theme_id>/csv/estimar", methods=["GET"])
def get_csv_estimate(theme_id: str) -> Response:
    return jsonify(datos_service.get_csv_estimate(theme_id, _args(), g.visitor))


@datos_router.route("/<theme_id>/detalle", methods=["GET"])
def get_detail(theme_id: str) -> Response:
    return jsonify(datos_service.get_detail(theme_id, _args(), g.visitor))


@datos_router.route("/<theme_id>/descargas", methods=["GET"])
def get_downloads(theme_id: str) -> Response:
    # Public address of the API up to the prefix of this blueprint (e.g. https://api.dev.impactu.colav.co/datos).
    prefix = request.path.rsplit("/", 2)[0]
    base_url = (settings.DATOS_API_PUBLIC_URL.rstrip("/") or request.host_url.rstrip("/")) + prefix
    return jsonify(datos_service.get_downloads(theme_id, _args(), g.visitor, base_url))
