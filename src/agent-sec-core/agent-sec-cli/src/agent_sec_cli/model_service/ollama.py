"""Ollama HTTP backend — implements ModelServiceClient protocol."""

import json
import logging
import urllib.error
import urllib.request
from typing import Any

log = logging.getLogger(__name__)


def _require_object_body(data: Any, base_url: str) -> dict[str, Any]:
    """Reject a non-object JSON body instead of returning it as a typed result.

    Ollama endpoints always answer with a JSON object; a 200 carrying an array,
    string, number, or ``null`` more likely comes from a proxy or greeting page.
    Callers index the result as a dict, so let it fail here as the documented
    RuntimeError path rather than later with ``AttributeError``.
    """
    if not isinstance(data, dict):
        raise RuntimeError(
            f"Ollama returned non-object JSON body (url={base_url}): "
            f"{type(data).__name__}"
        )
    return data


class OllamaClient:
    """Ollama HTTP backend for model inference.

    Communicates with an Ollama instance via its REST API.
    Implements the ModelServiceClient protocol.
    """

    def __init__(
        self, base_url: str = "http://localhost:11434", timeout: int = 30
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout

    def check_model(self, model: str) -> bool:
        """GET /api/tags — check if *model* is loaded in Ollama.

        Returns True if found, False on any error or if model is absent.
        """
        try:
            req = urllib.request.Request(f"{self._base_url}/api/tags", method="GET")
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                data = json.loads(resp.read())
                names = [m.get("name", "") for m in data.get("models", [])]
                # Match exact name or name:tag prefix (e.g. "warden"
                # matches "warden:latest" but not "warden-tmp").
                found = any(n == model or n.startswith(model + ":") for n in names)
                if found:
                    log.info("Model '%s' verified in Ollama.", model)
                else:
                    log.warning(
                        "Ollama reachable but model '%s' not in: %s", model, names
                    )
                return found
        except Exception as exc:
            log.warning("Ollama check_model failed (url=%s): %s", self._base_url, exc)
            return False

    def generate(
        self,
        model: str,
        prompt: str,
        *,
        raw: bool = True,
        stream: bool = False,
        logprobs: bool = False,
        top_logprobs: int = 0,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """POST /api/generate — send a generation request to Ollama.

        Returns the parsed JSON response body.
        Raises RuntimeError if Ollama is unreachable, returns an HTTP error, or
        returns a non-object JSON body.
        """
        payload_dict: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "stream": stream,
            "raw": raw,
        }
        if logprobs:
            payload_dict["logprobs"] = True
            payload_dict["top_logprobs"] = top_logprobs
        if options:
            payload_dict["options"] = options

        payload = json.dumps(payload_dict).encode("utf-8")

        req = urllib.request.Request(
            f"{self._base_url}/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                data = json.loads(resp.read())
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f"Ollama request failed (url={self._base_url}): {exc}"
            ) from exc
        except Exception as exc:
            raise RuntimeError(f"Ollama request error: {exc}") from exc

        return _require_object_body(data, self._base_url)

    def chat(
        self,
        model: str,
        messages: list[dict[str, str]],
        *,
        format: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """POST /api/chat — send a chat request with structured messages.

        Returns the parsed JSON response body.
        Raises RuntimeError if Ollama is unreachable, returns an HTTP error, or
        returns a non-object JSON body.
        """
        payload_dict: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
        }
        if format is not None:
            payload_dict["format"] = format
        if options is not None:
            payload_dict["options"] = options

        payload = json.dumps(payload_dict).encode("utf-8")

        req = urllib.request.Request(
            f"{self._base_url}/api/chat",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                data = json.loads(resp.read())
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f"Ollama chat request failed (url={self._base_url}): {exc}"
            ) from exc
        except Exception as exc:
            raise RuntimeError(f"Ollama chat request error: {exc}") from exc

        return _require_object_body(data, self._base_url)
