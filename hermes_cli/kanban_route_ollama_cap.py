"""Does an Ollama run route really load at its context cap? (hermes-agent-dkt.70)

dkt.59 sends the route's cap as ``options.num_ctx``, but Ollama (0.40.19 here) ignores options on
its OpenAI-compatible ``/v1`` endpoint, the one run workers use. It loads the model at the model's
own default instead: the Modelfile's ``PARAMETER num_ctx``, else the server's
``OLLAMA_CONTEXT_LENGTH``, else what Ollama picks (262144 tokens, about 14 GB, for ``ornith:9b``).
A native preload with ``options.num_ctx`` does not help: the next ``/v1`` request has different
options, and Ollama reloads the model at its default ("runner options changed").

So the supported path is a model that loads at the cap on its own: a capped variant (a Modelfile
with ``FROM <model>`` and ``PARAMETER num_ctx <cap>``, named in the route's ``plan_models``), or a
server-wide ``OLLAMA_CONTEXT_LENGTH`` equal to the cap. Qualification checks it the way a worker
would meet it: one ``/v1`` request of one token, then Ollama's ``/api/ps``. A model that Ollama
loaded at any other window fails the route's qualification, so it is never offered.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

LOAD_TIMEOUT_SECONDS = 600.0  # a cold load of a large model, or one queued behind another load


def _http_post(url: str, payload: dict, timeout: float) -> Any:
    import httpx
    with httpx.Client(timeout=timeout) as client:
        resp = client.post(url, json=payload)
        resp.raise_for_status()
        return resp.json()


def _http_get(url: str, timeout: float) -> Any:
    import httpx
    with httpx.Client(timeout=timeout) as client:
        resp = client.get(url)
        resp.raise_for_status()
        return resp.json()


def _is_ollama(endpoint: str) -> bool:
    from agent.model_metadata import detect_local_server_type
    try:
        return detect_local_server_type(endpoint) == "ollama"
    except Exception:
        return False


def _root(endpoint: str) -> str:
    from agent.model_metadata import _server_root
    return _server_root(endpoint)


def capped_variant_hint(model: str, cap: int) -> str:
    name = f"{model}-ctx{cap // 1024}k"  # ornith:9b -> ornith:9b-ctx64k
    return (f"create a capped variant (a Modelfile with \"FROM {model}\" and \"PARAMETER num_ctx {cap}\", "
            f"then `ollama create {name} -f Modelfile`) and name it in the route's plan_models, "
            f"or set OLLAMA_CONTEXT_LENGTH={cap} on the Ollama server")


def loaded_context(endpoint: str, model: str, *, get: Callable[[str, float], Any] = _http_get) -> Optional[int]:
    """The window Ollama has ``model`` loaded at (``/api/ps``), or None when it is not loaded."""
    data = get(f"{_root(endpoint)}/api/ps", 10.0) or {}
    for entry in data.get("models") or []:
        if model in (entry.get("name"), entry.get("model")):
            value = entry.get("context_length")
            return int(value) if isinstance(value, (int, float)) else None
    return None


def served_context(
    endpoint: str, model: str, cap: Optional[int], *,
    post: Callable[[str, dict, float], Any] = _http_post, get: Callable[[str, float], Any] = _http_get,
    is_ollama: Callable[[str], bool] = _is_ollama,
) -> tuple[Optional[int], Optional[str]]:
    """``(window Ollama loaded, problem)`` for a route on ``endpoint`` serving ``model`` under
    ``cap``. ``(None, None)`` when there is nothing to check (no cap, or not an Ollama server).
    The problem is None when Ollama loaded the model at exactly the cap."""
    if not cap or not endpoint.lower().startswith(("http://", "https://")) or not is_ollama(endpoint):
        return None, None
    try:
        # A worker's request, minus everything but the model: Ollama loads it the way it would for the worker.
        post(f"{_root(endpoint)}/v1/chat/completions",
             {"model": model, "messages": [{"role": "user", "content": "ok"}], "max_tokens": 1, "stream": False},
             LOAD_TIMEOUT_SECONDS)
        loaded = loaded_context(endpoint, model, get=get)
    except Exception as exc:
        return None, f"Ollama could not load {model} to check its context window: {type(exc).__name__}: {exc}"
    if loaded is None:
        return None, f"Ollama answered for {model} but does not list it as loaded, so its context window is unknown"
    if loaded != cap:
        return loaded, (f"Ollama loaded {model} at {loaded} tokens, not the route's context_length {cap}: "
                        f"it ignores num_ctx on its OpenAI-compatible endpoint. To qualify the route, "
                        + capped_variant_hint(model, cap))
    return loaded, None


__all__ = ["LOAD_TIMEOUT_SECONDS", "capped_variant_hint", "loaded_context", "served_context"]
