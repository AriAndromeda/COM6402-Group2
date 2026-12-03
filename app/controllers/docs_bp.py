"""OpenAPI / Swagger documentation endpoints."""

from pathlib import Path

import yaml
from flask import Blueprint, Response, jsonify
from flask_swagger_ui import get_swaggerui_blueprint

# Repo-root openapi.yaml (…/COM6402-Group2/openapi.yaml)
_OPENAPI_PATH = Path(__file__).resolve().parents[2] / "openapi.yaml"

bp = Blueprint("docs", __name__)

SWAGGER_URL = "/api/docs"
API_URL = "/api/openapi.json"

swagger_ui_bp = get_swaggerui_blueprint(
    SWAGGER_URL,
    API_URL,
    config={"app_name": "HeatShield API"},
)


def load_openapi_document():
    """Load and return the OpenAPI document as a Python dict."""
    with _OPENAPI_PATH.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


@bp.get("/api/openapi.yaml")
def openapi_yaml():
    """Serve the raw OpenAPI YAML document."""
    return Response(
        _OPENAPI_PATH.read_text(encoding="utf-8"),
        mimetype="application/yaml",
    )


@bp.get("/api/openapi.json")
def openapi_json():
    """Serve the OpenAPI document as JSON (used by Swagger UI)."""
    return jsonify(load_openapi_document())
