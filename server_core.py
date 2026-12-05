"""Wan MCP catalog and Muapi client.

Works today against the live Wan 3.0 endpoints on Muapi. The model slug
prefix is configurable with WAN_MODEL (default "wan3.0"). Wan 4.0
has not been announced and Muapi has no Wan 4.0 endpoint; nothing here assumes one.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any
from urllib.parse import quote

import requests


API_BASE = os.getenv("MUAPI_BASE_URL", "https://api.muapi.ai/api/v1").rstrip("/")
HTTP_TIMEOUT = float(os.getenv("MUAPI_HTTP_TIMEOUT", "120"))
POLL_INTERVAL = float(os.getenv("MUAPI_POLL_INTERVAL", "5"))
POLL_TIMEOUT = float(os.getenv("MUAPI_POLL_TIMEOUT", "900"))

ASPECT_RATIOS = ["adaptive", "16:9", "9:16", "1:1", "4:3", "3:4"]
RESOLUTIONS = ["480p", "720p", "1080p"]
MIN_DURATION = 2
MAX_DURATION = 30


def model_prefix() -> str:
    """Slug prefix, read at call time so WAN_MODEL can be changed per process."""
    return (os.getenv("WAN_MODEL") or "wan3.0").strip().strip("/")


def _string(description: str, *, uri: bool = False) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "string", "description": description}
    if uri:
        schema["format"] = "uri"
    return schema


def _urls(description: str, maximum: int, *, minimum: int = 0) -> dict[str, Any]:
    return {
        "type": "array",
        "description": description,
        "items": {"type": "string", "format": "uri"},
        "minItems": minimum,
        "maxItems": maximum,
    }


def _common() -> dict[str, Any]:
    return {
        "resolution": {"type": "string", "description": "Output resolution.", "enum": RESOLUTIONS, "default": "720p"},
        "aspect_ratio": {
            "type": "string",
            "description": "Output frame aspect ratio.",
            "enum": ASPECT_RATIOS,
            "default": "16:9",
        },
        "duration": {
            "type": "integer",
            "description": f"Output video duration in whole seconds ({MIN_DURATION}-{MAX_DURATION}).",
            "default": 5,
            "minimum": MIN_DURATION,
            "maximum": MAX_DURATION,
        },
        "thinking_mode": {
            "type": "boolean",
            "description": "Enable deep-thinking mode for complex prompts.",
            "default": False,
        },
        "enable_audio": {
            "type": "boolean",
            "description": "Generate synchronized audio.",
            "default": True,
        },
        "seed": {
            "type": "integer",
            "description": "Random seed (-1 for random).",
            "default": -1,
            "minimum": -1,
            "maximum": 2147483647,
        },
    }


def _tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "properties": {"request_id": {"type": "string"}, "status": {"type": "string"}},
            "additionalProperties": True,
        },
    }


TOOLS: list[dict[str, Any]] = [
    _tool(
        "wan_text_to_video",
        "Generate a Wan video with synchronized audio from a text prompt (live Wan 3.0 endpoint by default; see WAN_MODEL).",
        {"prompt": _string("Describe the video to generate."), **_common()},
        ["prompt"],
    ),
    _tool(
        "wan_image_to_video",
        "Animate a source image with Wan from a motion prompt, optionally guiding the end with a last-frame image.",
        {
            "prompt": _string("Describe the motion and scene direction."),
            "image_url": _string("Public URL of the source image.", uri=True),
            "last_image": _string("Optional public URL of the desired final frame.", uri=True),
            **_common(),
        },
        ["prompt", "image_url"],
    ),
    _tool(
        "wan_reference_to_video",
        "Generate a Wan video guided by reference images, videos and/or audio. At least one reference is required. "
        "References are identified by their array order in the prompt.",
        {
            "prompt": _string("Describe how the references should guide the video."),
            "images_list": _urls("Reference image URLs (up to 10).", 10),
            "videos_list": _urls("Reference video URLs (up to 5; MP4/MOV, 1-15s each).", 5),
            "audios_list": _urls("Reference audio URLs (up to 5).", 5),
            **_common(),
        },
        ["prompt"],
    ),
    _tool(
        "wan_get_result",
        "Get the status and output of a submitted Wan request. Call again with the same request_id "
        "while status is queued or processing, or set wait_until_done to poll until a terminal status.",
        {
            "request_id": _string("The request_id returned by a generation tool."),
            "wait_until_done": {
                "type": "boolean",
                "description": "Keep polling until completion/failure or the configured timeout.",
                "default": False,
            },
        },
        ["request_id"],
    ),
]
TOOL_BY_NAME = {tool["name"]: tool for tool in TOOLS}

# tool name -> slug suffix appended to the model prefix
ROUTE_SUFFIX = {
    "wan_text_to_video": "text-to-video",
    "wan_image_to_video": "image-to-video",
    "wan_reference_to_video": "reference-to-video",
}


def endpoint_for(tool_name: str) -> str:
    return f"{model_prefix()}-{ROUTE_SUFFIX[tool_name]}"


class MuApiError(RuntimeError):
    """Safe user-facing Muapi error."""

    def __init__(self, status_code: int, code: str = "MUAPI_REQUEST_FAILED") -> None:
        self.status_code = status_code
        self.code = code
        super().__init__(f"Muapi request failed ({code}, HTTP {status_code})")

    def as_dict(self) -> dict[str, Any]:
        return {"error": {"type": "muapi_error", "code": self.code, "status_code": self.status_code}}


def api_key_from_env() -> str:
    return os.getenv("MUAPI_API_KEY") or os.getenv("MUAPIAPP_API_KEY") or ""


def _validate_value(name: str, value: Any, schema: dict[str, Any]) -> None:
    expected = schema.get("type")
    if expected == "string":
        if not isinstance(value, str):
            raise ValueError(f"{name} must be a string")
        if schema.get("format") == "uri" and not value.strip():
            raise ValueError(f"{name} must be a non-empty URL")
    elif expected == "integer":
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValueError(f"{name} must be an integer")
        if "minimum" in schema and value < schema["minimum"]:
            raise ValueError(f"{name} must be at least {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ValueError(f"{name} must be at most {schema['maximum']}")
    elif expected == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"{name} must be a boolean")
    elif expected == "array":
        if not isinstance(value, list):
            raise ValueError(f"{name} must be a list")
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", len(value)):
            raise ValueError(
                f"{name} must contain between {schema.get('minItems', 0)} "
                f"and {schema.get('maxItems', 'unlimited')} item(s)"
            )
        for index, item in enumerate(value):
            _validate_value(f"{name}[{index}]", item, schema.get("items", {}))
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{name} must be one of: {', '.join(schema['enum'])}")


def build_request(tool_name: str, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Validate arguments and map a generation tool to its Muapi endpoint slug."""
    if tool_name not in TOOL_BY_NAME:
        raise ValueError(f"Unknown tool: {tool_name}")
    if tool_name not in ROUTE_SUFFIX:
        raise ValueError(f"{tool_name} is not a generation tool")
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")

    schema = TOOL_BY_NAME[tool_name]["inputSchema"]
    properties = schema["properties"]
    unknown = set(arguments) - set(properties)
    if unknown:
        raise ValueError(f"Unsupported argument(s): {', '.join(sorted(unknown))}")
    missing = set(schema["required"]) - set(arguments)
    if missing:
        raise ValueError(f"Missing required argument(s): {', '.join(sorted(missing))}")
    for name, value in arguments.items():
        _validate_value(name, value, properties[name])
    for name in schema["required"]:
        if properties[name].get("type") == "string" and not arguments[name].strip():
            raise ValueError(f"{name} is required")

    if tool_name == "wan_reference_to_video":
        if not any(arguments.get(k) for k in ("images_list", "videos_list", "audios_list")):
            raise ValueError("Provide at least one reference image, video or audio")

    payload = {k: v for k, v in arguments.items() if v is not None}
    if "prompt" in payload:
        payload["prompt"] = payload["prompt"].strip()
    return endpoint_for(tool_name), payload


class MuApiClient:
    def __init__(self, api_key: str) -> None:
        if not api_key:
            raise ValueError("MUAPI_API_KEY is not configured")
        self.api_key = api_key

    @property
    def headers(self) -> dict[str, str]:
        return {"x-api-key": self.api_key, "Content-Type": "application/json"}

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = requests.request(
                method, f"{API_BASE}/{path.lstrip('/')}", headers=self.headers, timeout=HTTP_TIMEOUT, **kwargs
            )
        except requests.RequestException as exc:
            raise MuApiError(503, "MUAPI_UNAVAILABLE") from exc
        try:
            body = response.json()
        except ValueError:
            body = None
        if not response.ok:
            code = "MUAPI_REQUEST_FAILED"
            if isinstance(body, dict):
                nested = body.get("error")
                if isinstance(nested, dict) and isinstance(nested.get("code"), str):
                    code = nested["code"]
                elif isinstance(body.get("code"), str):
                    code = body["code"]
            raise MuApiError(response.status_code, code)
        return body if body is not None else {}

    def submit(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        result = self._request("POST", endpoint, json=payload)
        if not isinstance(result, dict):
            raise MuApiError(502, "MUAPI_INVALID_RESPONSE")
        request_id = result.get("request_id") or result.get("id")
        if not isinstance(request_id, str) or not request_id:
            raise MuApiError(502, "MUAPI_MISSING_REQUEST_ID")
        return {**result, "request_id": request_id}

    def get_result(self, request_id: str) -> dict[str, Any]:
        result = self._request("GET", f"predictions/{quote(request_id, safe='')}/result")
        if not isinstance(result, dict):
            raise MuApiError(502, "MUAPI_INVALID_RESPONSE")
        return result

    def wait_for_result(self, request_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + POLL_TIMEOUT
        terminal = {"completed", "succeeded", "done", "failed", "error", "canceled", "cancelled"}
        while time.monotonic() < deadline:
            result = self.get_result(request_id)
            if str(result.get("status", "")).lower() in terminal:
                return result
            time.sleep(POLL_INTERVAL)
        raise MuApiError(504, "MUAPI_POLL_TIMEOUT")


def execute_tool(
    tool_name: str, arguments: dict[str, Any] | None, api_key: str, *, wait: bool = False
) -> dict[str, Any]:
    arguments = dict(arguments or {})
    if tool_name not in TOOL_BY_NAME:
        raise ValueError(f"Unknown tool: {tool_name}")
    client = MuApiClient(api_key)

    if tool_name == "wan_get_result":
        request_id = arguments.get("request_id")
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("request_id is required")
        if set(arguments) - {"request_id", "wait_until_done"}:
            raise ValueError("Unsupported argument(s) for wan_get_result")
        wait_for_done = arguments.get("wait_until_done", False)
        if not isinstance(wait_for_done, bool):
            raise ValueError("wait_until_done must be a boolean")
        if wait_for_done:
            return client.wait_for_result(request_id)
        return client.get_result(request_id)

    endpoint, payload = build_request(tool_name, arguments)
    submitted = client.submit(endpoint, payload)
    if not wait:
        return {"request_id": submitted["request_id"], "status": submitted.get("status", "queued")}
    return client.wait_for_result(submitted["request_id"])


def as_text(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False)
