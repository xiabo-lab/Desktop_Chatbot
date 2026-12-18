"""Claude Messages API adapter for the assistant's conversation and vision."""

from __future__ import annotations

import json
import logging
import re
import time

from .client import MAX_TOOL_ROUNDS, Reply

log = logging.getLogger(__name__)

#: How hard the model thinks. A spoken answer is waited for in silence, and
#: everyday chat does as well at `low` as higher up while answering sooner.
EFFORT = "low"

#: Added to `max_output_tokens` for every request. Claude 5 models think by
#: default and the thinking counts against `max_tokens`, so a 400-token cap
#: sized for a spoken answer could be spent before any text was written —
#: which this client reports as "I ran out of room". The length of the answer
#: itself is held by the system prompt, not by this number.
THINKING_HEADROOM = 2048

#: The server-side web search tool for Claude 4.6 and later models.
WEB_SEARCH_TOOL = "web_search_20260318"

_STARTUP_TOOL = {
    "type": "function",
    "name": "startup_check",
    "description": "Do not call this. It checks tool support at startup.",
    "parameters": {"type": "object", "properties": {}, "required": [],
                    "additionalProperties": False},
}


class AnthropicClient:
    """One Anthropic client, with a bounded local tool-use loop."""

    def __init__(self, cfg, api_key: str):
        self.cfg = cfg
        self.model = cfg.model
        self._client = None
        self._error: str | None = None
        self._probed: bool | None = None

        if not api_key:
            self._error = ("no ANTHROPIC_API_KEY in the environment or a Claude "
                           "key file")
            log.error("Claude conversation is disabled: %s", self._error)
            return

        try:
            from anthropic import Anthropic
        except ImportError as exc:
            self._error = f"the anthropic package is not installed ({exc})"
            log.error("Claude conversation is disabled: %s", self._error)
            return

        self._client = Anthropic(api_key=api_key, timeout=cfg.timeout_s,
                                 max_retries=0)
        log.info("Claude client ready for model %r", self.model)

    @property
    def available(self) -> bool:
        return self._client is not None

    @property
    def error(self) -> str | None:
        return self._error

    def probe(self) -> tuple[bool, str]:
        """Send a real Messages request with a tool schema at startup."""
        if not self.available:
            return False, self._error or "no client"

        started = time.monotonic()
        try:
            response = self._create(
                model=self.model,
                system="Answer in one word.",
                messages=[{"role": "user",
                           "content": "Reply with the word ready."}],
                tools=_anthropic_tools([_STARTUP_TOOL]),
                max_tokens=min(64, self.cfg.max_output_tokens),
            )
        except Exception as exc:  # noqa: BLE001
            self._probed = False
            detail = _explain(exc, self.model)
            log.error("Claude model %r is not usable: %s", self.model, detail)
            return False, detail

        self._probed = True
        ms = (time.monotonic() - started) * 1000
        log.info("Claude model %r answered in %.0f ms", self.model, ms)
        return True, f"answered in {ms:.0f} ms"

    def respond(self, conversation, system: str, toolbox=None) -> Reply:
        """Answer one turn and run at most three rounds of local tools."""
        if not self.available:
            return Reply(ok=False, error=self._error or "no client")

        started = time.monotonic()
        called: list[str] = []
        schemas = toolbox.schemas() if toolbox is not None else []
        tools = _anthropic_tools(schemas) if schemas else None
        messages = _anthropic_messages(conversation.items())

        for round_number in range(MAX_TOOL_ROUNDS + 1):
            offered = tools if round_number < MAX_TOOL_ROUNDS else None
            try:
                response = self._create(
                    model=self.model,
                    system=system,
                    messages=messages,
                    tools=offered,
                    max_tokens=self.cfg.max_output_tokens,
                )
            except Exception as exc:  # noqa: BLE001
                detail = _explain(exc, self.model)
                log.warning("Claude request failed: %s", detail)
                return Reply(ok=False, error=detail,
                             ms=(time.monotonic() - started) * 1000,
                             tool_calls=called)

            blocks = [_as_dict(block) for block in response.content]
            text = _text(blocks)
            calls = [block for block in blocks
                     if block.get("type") == "tool_use"]
            server_search = any(block.get("type") == "server_tool_use"
                                and block.get("name") == "web_search"
                                for block in blocks)
            if server_search:
                called.append("web_search")

            if response.stop_reason == "max_tokens":
                return Reply(ok=False,
                             error="I ran out of room before finishing that answer.",
                             ms=(time.monotonic() - started) * 1000,
                             tool_calls=called)

            if calls:
                if toolbox is None:
                    return Reply(ok=False, error="Claude asked for a tool that "
                                 "is not available here",
                                 ms=(time.monotonic() - started) * 1000,
                                 tool_calls=called)

                # Preserve Anthropic's exact response blocks within this turn;
                # the request IDs and any server-tool results must stay paired.
                messages.append({"role": "assistant", "content": blocks})
                results = []
                tool_outputs = []
                saved_calls = []
                for call in calls:
                    name = str(call.get("name", ""))
                    call_id = str(call.get("id", ""))
                    arguments = call.get("input")
                    if not isinstance(arguments, dict):
                        arguments = {}
                    called.append(name)
                    result = toolbox.call(
                        name, json.dumps(arguments, ensure_ascii=False))
                    tool_outputs.append(result)
                    results.append({"type": "tool_result",
                                    "tool_use_id": call_id,
                                    "content": result})
                    saved_calls.append({
                        "type": "function_call", "call_id": call_id,
                        "name": name,
                        "arguments": json.dumps(arguments, ensure_ascii=False),
                    })
                conversation.assistant_tool_calls(saved_calls)
                for call, result in zip(calls, tool_outputs):
                    conversation.tool_result(str(call.get("id", "")), result)
                messages.append({"role": "user", "content": results})
                continue

            if response.stop_reason == "pause_turn":
                # Server-side web search can pause a turn before its final
                # answer. Return the exact assistant blocks on the next call.
                messages.append({"role": "assistant", "content": blocks})
                continue

            text = text.strip()
            conversation.assistant(text)
            return Reply(text=text, ok=bool(text),
                         error="" if text else "Claude returned no text",
                         ms=(time.monotonic() - started) * 1000,
                         tool_calls=called)

        return Reply(ok=False, error="the Claude conversation did not finish",
                     ms=(time.monotonic() - started) * 1000,
                     tool_calls=called)

    def describe_image(self, data_url: str, instruction: str,
                       question: str = "") -> Reply:
        """Send one JPEG/PNG image to Claude without adding it to history."""
        if not self.available:
            return Reply(ok=False, error=self._error or "no client")

        match = re.fullmatch(r"data:(image/(?:jpeg|png|gif|webp));base64,(.+)",
                             data_url, re.DOTALL)
        if not match:
            return Reply(ok=False, error="the camera image format is unsupported")

        started = time.monotonic()
        content = []
        prompt = question.strip() or "What do you see?"
        content.append({"type": "text", "text": prompt})
        content.append({"type": "image", "source": {
            "type": "base64", "media_type": match.group(1),
            "data": match.group(2),
        }})
        try:
            response = self._create(
                model=self.cfg.vision,
                system=instruction,
                messages=[{"role": "user", "content": content}],
                tools=None,
                max_tokens=self.cfg.max_output_tokens,
                timeout=self.cfg.vision_timeout_s,
            )
        except Exception as exc:  # noqa: BLE001
            detail = _explain(exc, self.cfg.vision)
            log.warning("Claude vision request failed: %s", detail)
            return Reply(ok=False, error=detail,
                         ms=(time.monotonic() - started) * 1000)

        text = _text([_as_dict(block) for block in response.content]).strip()
        return Reply(text=text, ok=bool(text),
                     error="" if text else "Claude described no image content",
                     ms=(time.monotonic() - started) * 1000)

    def _create(self, *, model, system, messages, tools, max_tokens,
                timeout=None):
        client = self._client
        if timeout is not None:
            client = client.with_options(timeout=timeout)
        kwargs = {"model": model,
                  "max_tokens": max_tokens + THINKING_HEADROOM,
                  "messages": messages,
                  "output_config": {"effort": EFFORT}}
        if system:
            kwargs["system"] = system
        if tools:
            kwargs["tools"] = tools

        last = None
        for attempt in range(self.cfg.max_retries + 1):
            try:
                return client.messages.create(**kwargs)
            except Exception as exc:  # noqa: BLE001
                last = exc
                if attempt >= self.cfg.max_retries or not _transient(exc):
                    raise
                time.sleep(min(0.25 * (attempt + 1), 0.75))
        raise last or RuntimeError("the Claude request could not be sent")

    def describe(self) -> dict:
        return {
            "provider": "anthropic",
            "model": self.model,
            "vision_model": self.cfg.vision,
            "available": self.available,
            "verified": self._probed,
            "error": self._error,
            "context_turns": self.cfg.context_turns,
        }

    def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                log.debug("closing the Claude client failed", exc_info=True)


def _anthropic_tools(schemas: list[dict]) -> list[dict]:
    tools = []
    for schema in schemas:
        if schema.get("type") == "web_search":
            tools.append({"type": WEB_SEARCH_TOOL, "name": "web_search",
                          "max_uses": 3})
            continue
        if schema.get("type") != "function":
            continue
        tools.append({
            "name": schema.get("name", ""),
            "description": schema.get("description", ""),
            "input_schema": schema.get("parameters") or {
                "type": "object", "properties": {}},
        })
    return tools


def _anthropic_messages(items: list[dict]) -> list[dict]:
    """Translate stored Responses items into Claude's alternating messages."""
    messages: list[dict] = []
    for item in items:
        kind = item.get("type")
        if kind == "function_call":
            raw = item.get("arguments", "{}")
            try:
                arguments = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, json.JSONDecodeError):
                arguments = {}
            if not isinstance(arguments, dict):
                arguments = {}
            _append_message(messages, "assistant", [{
                "type": "tool_use", "id": item.get("call_id", ""),
                "name": item.get("name", ""), "input": arguments,
            }])
        elif kind == "function_call_output":
            _append_message(messages, "user", [{
                "type": "tool_result",
                "tool_use_id": item.get("call_id", ""),
                "content": item.get("output", ""),
            }])
        elif item.get("role") in {"user", "assistant"}:
            _append_message(messages, item["role"], item.get("content", ""))
    return messages


def _append_message(messages: list[dict], role: str, content) -> None:
    if messages and messages[-1]["role"] == role:
        previous = messages[-1]["content"]
        if not isinstance(previous, list):
            previous = [{"type": "text", "text": previous}]
        additions = content if isinstance(content, list) else [
            {"type": "text", "text": content}]
        previous.extend(additions)
        messages[-1]["content"] = previous
    else:
        messages.append({"role": role, "content": content})


def _as_dict(block) -> dict:
    if isinstance(block, dict):
        return block
    dump = getattr(block, "model_dump", None)
    if callable(dump):
        return dump(exclude_none=True)
    return {"type": getattr(block, "type", ""),
            "text": getattr(block, "text", "")}


def _text(blocks: list[dict]) -> str:
    return "\n".join(str(block.get("text", "")) for block in blocks
                     if block.get("type") == "text" and block.get("text"))


def _transient(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    status = getattr(exc, "status_code", None)
    return (any(word in name for word in ("timeout", "connection"))
            or status in (408, 409, 429, 500, 502, 503, 504))


def _explain(exc: Exception, model: str) -> str:
    status = getattr(exc, "status_code", None)
    name = type(exc).__name__.lower()
    if status == 401:
        return "Claude rejected the API key"
    if status == 403:
        return "the Claude API key does not have access to this model"
    if status == 404:
        return f"Claude does not recognize model {model!r}; check llm.model"
    if status == 429:
        return "the Claude account is rate limited or out of quota"
    if "timeout" in name:
        return "the Claude API did not answer in time"
    if status in (500, 502, 503, 504):
        return "the Claude API returned a server error"
    if status:
        return f"the Claude API returned HTTP {status}"
    return f"the Claude API connection failed ({type(exc).__name__})"
