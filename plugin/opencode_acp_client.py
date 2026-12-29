"""OpenCode-compatible shim that forwards Hermes requests to `opencode acp`.

This adapter lets Hermes treat the OpenCode ACP server as a chat-style
backend. It keeps ONE persistent ACP process + session per (command, args,
cwd), sends the formatted conversation as prompts, collects text chunks,
and converts the result back into the minimal shape Hermes expects from an
OpenAI client.  Model switches reuse the same session and apply the new
model in place via session/set_config_option (1:1 session continuation).

Wire protocol: JSON-RPC 2.0 over stdio (Agent Client Protocol v1).
OpenCode's `opencode acp` speaks the same protocol as Copilot's
`copilot --acp --stdio`, so this client mirrors copilot_acp_client.py
with provider-specific adjustments.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shlex
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from openai.types.chat.chat_completion_message_tool_call import (
    ChatCompletionMessageToolCall,
    Function,
)

from agent.file_safety import get_read_block_error, get_write_denied_error, is_write_approval_required
from agent.redact import redact_sensitive_text
from tools.environments.local import hermes_subprocess_env

ACP_MARKER_BASE_URL = "acp://opencode"
_DEFAULT_TIMEOUT_SECONDS = 900.0

_TOOL_CALL_BLOCK_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL)
_TOOL_CALL_JSON_RE = re.compile(r"\{\s*\"id\"\s*:\s*\"[^\"]+\"\s*,\s*\"type\"\s*:\s*\"function\"\s*,\s*\"function\"\s*:\s*\{.*?\}\s*\}", re.DOTALL)
# OpenCode's OWN tool-call serialization (what `opencode acp` actually emits):
#   <tool_call>
#   <parameter=arguments>{"city":"Tokyo"}</parameter>
#   <parameter=name>get_weather</parameter>
#   </function>            <- stray closer, opencode emits it without an opener
#   </tool_call>
# The <parameter=name>/<parameter=arguments> tags may appear in either order.
_TOOL_CALL_OPENCODE_RE = re.compile(r"<tool_call>(.*?)</tool_call>", re.DOTALL)
_OPENCODE_PARAM_NAME_RE = re.compile(r"<parameter=name>(.*?)</parameter>", re.DOTALL)
_OPENCODE_PARAM_ARGS_RE = re.compile(r"<parameter=arguments>(.*?)</parameter>", re.DOTALL)


def _normalise_model(value: str | None) -> str:
    """Normalise a model id for comparison: strip the ``opencode/`` prefix."""
    v = (value or "").strip()
    if v.lower().startswith("opencode/"):
        return v[len("opencode/"):]
    return v


def _resolve_catalog_model(
    requested: str | None,
    catalog: list[str],
) -> tuple[str | None, list[str]]:
    """Resolve a requested model id against the session's advertised catalog.

    OpenCode V1 (1.x) advertised bare model names ("deepseek-v4-flash");
    V2 (2.x) advertises full ``provider/model`` ids ("openai/gpt-4o-mini")
    and validates ``session/set_config_option`` against that list.  Accept
    both generations by *matching* the request against the catalog — never
    by sending an id we cannot verify — and always return the catalog-exact
    spelling to send back to the server.

    Returns ``(resolved, suggestions)``:

    * resolved — the catalog-exact id to send; the request itself when the
      catalog is empty (unknown/old server, nothing to verify against); or
      None when the request matches nothing.
    * suggestions — catalog entries sharing the model part, for error text.
    """
    want = (requested or "").strip()
    if not want:
        return None, []
    if not catalog:
        # Server did not advertise a catalog — send verbatim, nothing to
        # verify against.  (Keeps unknown ACP servers working as before.)
        return want, []
    if want in catalog:
        return want, []
    by_lower = {c.lower(): c for c in catalog}
    if want.lower() in by_lower:
        return by_lower[want.lower()], []
    # V1 form: catalog holds bare names, request carries a provider prefix
    # ("opencode/deepseek-v4-flash" -> "deepseek-v4-flash").
    bare = want.rsplit("/", 1)[-1].strip()
    if bare != want:
        if bare in catalog:
            return bare, []
        if bare.lower() in by_lower:
            return by_lower[bare.lower()], []
    # Bare V1-style request against a V2 catalog: match the model part of
    # "provider/model" entries ("gpt-4o-mini" -> "openai/gpt-4o-mini").
    # On ambiguity prefer an OpenCode-hosted tier ("opencode/" or
    # "opencode-go/"), since those need no extra provider auth.
    suggestions = [c for c in catalog if c.rsplit("/", 1)[-1].lower() == bare.lower()]
    if suggestions:
        hosted = [
            c for c in suggestions
            if c.startswith(("opencode/", "opencode-go/"))
        ]
        if len(hosted) == 1:
            return hosted[0], suggestions
        if len(suggestions) == 1:
            return suggestions[0], suggestions
    return None, suggestions


def _unresolved_model_error(requested: str, suggestions: list[str]) -> RuntimeError:
    """Error for a requested model that matches no advertised catalog entry."""
    hint = ""
    if suggestions:
        hint = f"Closest matches: {', '.join(suggestions[:5])}. "
    return RuntimeError(
        f"OpenCode ACP: requested model '{requested}' is not in this session's "
        f"model catalog. {hint}"
        "OpenCode 2.x advertises full provider/model ids (e.g. "
        "'opencode/deepseek-v4.1-flash-free', 'openai/gpt-4o-mini') and validates "
        "session/set_config_option against them. Pick a live id with "
        "`hermes model` or use a full provider/model id."
    )


def _augment_prompt_error(
    exc: BaseException,
    session_model: str | None,
) -> BaseException:
    """Clarify common OpenCode 2.x prompt failures for the Hermes side.

    * "Model unavailable" — the id is cataloged (V2 lists every known model,
      including ones whose provider you are not signed into) but not runnable
      with the current OpenCode credentials.
    * "OpenCode Go is active" — OpenCode's Go provider is selected as the
      active provider; it only serves its own ``opencode-go/…`` models.

    Rewrite both into the likely cause and the fix; pass everything else
    through unchanged.
    """
    lowered = str(exc).lower()
    if session_model and "model unavailable" in lowered:
        return RuntimeError(
            f"OpenCode ACP: model '{session_model}' is listed in the session's "
            f"catalog but the server refused to run it: {exc}. The provider "
            "behind that model is most likely not signed in — run "
            "`opencode auth login` or pick a model from a provider you are "
            "signed into (e.g. the `opencode/…` tier), then retry."
        )
    if "opencode go is active" in lowered:
        return RuntimeError(
            f"OpenCode ACP: the session is on model '{session_model or '?'}' "
            f"but OpenCode Go is the active provider: {exc}. Pick an "
            "`opencode-go/…` model (or switch OpenCode's active provider), "
            "then retry."
        )
    return exc


def _resolve_command() -> str:
    return (
        os.getenv("HERMES_OPENCODE_ACP_COMMAND", "").strip()
        or os.getenv("OPENCODE_BIN", "").strip()
        or "opencode"
    )


def _resolve_args() -> list[str]:
    raw = os.getenv("HERMES_OPENCODE_ACP_ARGS", "").strip()
    if not raw:
        return ["acp"]
    return shlex.split(raw)


def _resolve_home_dir() -> str:
    home = os.environ.get("HOME", "").strip()
    if home:
        return home
    expanded = os.path.expanduser("~")
    if expanded and expanded != "~":
        return expanded
    try:
        import pwd
        resolved = pwd.getpwuid(os.getuid()).pw_dir.strip()
        if resolved:
            return resolved
    except Exception:
        pass
    return "/tmp"


def _build_subprocess_env(model: str | None = None) -> dict[str, str]:
    env = hermes_subprocess_env(inherit_credentials=True)
    home = _resolve_home_dir()
    env["HOME"] = home
    from hermes_constants import apply_subprocess_home_env
    apply_subprocess_home_env(env)
    # Pass the model through to OpenCode via env var (best-effort hint;
    # the authoritative lever is session/set_config_option, which the
    # resolver feeds catalog-exact ids).  V1 expected bare model names,
    # V2 expects the same full "provider/model" ids its catalog advertises
    # — pass the id through unchanged so both generations keep working.
    if model:
        env["OPENCODE_MODEL"] = model
    return env


def _jsonrpc_error(message_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": message_id,
        "error": {
            "code": code,
            "message": message,
        },
    }


def _permission_denied(message_id: Any) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": message_id,
        "result": {
            "outcome": {
                "outcome": "cancelled",
            }
        },
    }


def _estimate_tokens(text: str) -> int:
    """Estimate token count from text.

    Fallback only — the preferred source is the real usage the ACP server
    returns in the session/prompt result (``result.usage``), which opencode
    acp fills in. Estimates are used when that block is absent (older
    servers, Copilot ACP).

    - English/Latin: ~1.3 tokens per whitespace-delimited word.
    - CJK runs: ~1 token per character (subword tokenizers emit ~1 token
      per CJK char; a slight overestimate is safer than an underestimate —
      undercounting is what causes mid-turn context overruns and cut-off
      responses).
    """
    if not text:
        return 0
    total = 0
    cjk_total = 0
    word_count = 0
    for word in text.split():
        cjk_in_word = sum(1 for ch in word if "\u4e00" <= ch <= "\u9fff")
        cjk_total += cjk_in_word
        stripped = word.strip(",.;:!?()[]{}<>\"'`~@#$%^&*_-+=|\\/")
        if stripped and len(stripped) > cjk_in_word:
            word_count += 1
    total += cjk_total  # ~1 token per CJK char
    total += int(word_count * 1.3)  # Latin words ~1.3 tokens each
    return max(1, total)


def _parse_acp_usage(raw: Any) -> dict[str, int] | None:
    """Normalize the ACP session/prompt result's usage block.

    opencode acp (>=1.18.20) reports real usage after each prompt:
      {"inputTokens": ..., "outputTokens": ..., "totalTokens": ...,
       "cachedReadTokens": ...}
    Returned as OpenAI-style buckets so Hermes' usage accounting sees the
    server's actual counts (input includes cached tokens, matching the
    OpenAI prompt_tokens contract). Returns None when the block is missing
    or all-zero — callers then fall back to _estimate_tokens().
    """
    if not isinstance(raw, dict):
        return None

    def _to_int(value: Any) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    input_tokens = _to_int(raw.get("inputTokens"))
    output_tokens = _to_int(raw.get("outputTokens"))
    cached_tokens = _to_int(raw.get("cachedReadTokens"))
    total_tokens = _to_int(raw.get("totalTokens"))
    if input_tokens <= 0 and output_tokens <= 0:
        return None
    # totalTokens as reported by opencode includes cached reads
    # (input + output + cached). Keep the OpenAI shape: prompt (incl.
    # cached) + completion, with cached broken out separately.
    if total_tokens <= 0:
        total_tokens = input_tokens + output_tokens
    return {
        "prompt_tokens": input_tokens,
        "completion_tokens": output_tokens,
        "total_tokens": total_tokens,
        "cached_tokens": cached_tokens,
    }


def _build_system_sections(
    model: str | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
) -> list[str]:
    """Build the ACP role/tool system sections shared by cold-start and
    incremental prompts."""
    sections: list[str] = [
        "You are being used as the active ACP agent backend for Hermes.",
        "Use ACP capabilities to complete tasks.",
        "IMPORTANT: If you take an action with a tool, you MUST output a tool call as a <tool_call> block — EITHER OpenAI shape (<tool_call>{...json...}</tool_call> with id/type/function{name,arguments}) OR your native format (<tool_call><parameter=name>fn</parameter><parameter=arguments>{json}</parameter></tool_call>). The host parses both.",
        "If no tool is needed, answer normally.",
    ]
    if model:
        sections.append(f"Hermes requested model hint: {model}")

    if isinstance(tools, list) and tools:
        tool_specs: list[dict[str, Any]] = []
        for t in tools:
            if not isinstance(t, dict):
                continue
            fn = t.get("function") or {}
            if not isinstance(fn, dict):
                continue
            name = fn.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            tool_specs.append(
                {
                    "name": name.strip(),
                    "description": fn.get("description", ""),
                    "parameters": fn.get("parameters", {}),
                }
            )
        if tool_specs:
            sections.append(
                "Available tools (OpenAI function schema). "
                "When using a tool, emit ONLY a <tool_call> block: "
                "<tool_call>{json}</tool_call> with id/type/function{name,arguments} "
                "(arguments must be a JSON string), or your native "
                "<tool_call><parameter=name>fn</parameter><parameter=arguments>{json}</parameter></tool_call>.\n"
                + json.dumps(tool_specs, ensure_ascii=False)
            )

    if tool_choice is not None:
        sections.append(f"Tool choice hint: {json.dumps(tool_choice, ensure_ascii=False)}")
    return sections


def _format_messages_as_prompt(
    messages: list[dict[str, Any]],
    model: str | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
) -> str:
    """Format the FULL conversation as a single ACP prompt.

    Used for first-turn / cold-start where OpenCode has no session context.
    For persistent sessions, use _format_incremental_prompt() instead.
    """
    sections: list[str] = _build_system_sections(model, tools, tool_choice)

    transcript = _render_transcript(messages)
    if transcript:
        sections.append("Conversation transcript:\n\n" + transcript)
    sections.append("Continue the conversation from the latest user request.")
    return "\n\n".join(section.strip() for section in sections if section and section.strip())


def _render_transcript(messages: list[dict[str, Any]]) -> str:
    """Render a message list as a labeled transcript for ACP prompting.

    Assistant tool calls are rendered inline so OpenCode can see which
    function it requested even when the content is empty.
    """
    transcript: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "unknown").strip().lower()
        if role not in {"system", "user", "assistant", "tool"}:
            role = "context"
        rendered = _render_message_content(message.get("content"))
        parts: list[str] = []
        if rendered:
            parts.append(rendered)
        if role == "assistant":
            tool_calls = message.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
                    if not isinstance(fn, dict):
                        continue
                    name = fn.get("name")
                    if not isinstance(name, str) or not name.strip():
                        continue
                    args = fn.get("arguments")
                    if not isinstance(args, str):
                        args = json.dumps(args, ensure_ascii=False)
                    parts.append(f"Tool call: {name}({args})")
        if not parts:
            continue
        label = {
            "system": "System",
            "user": "User",
            "assistant": "Assistant",
            "tool": "Tool",
            "context": "Context",
        }.get(role, role.title())
        transcript.append(f"{label}:\n" + "\n".join(parts))
    return "\n\n".join(transcript)


# A lone short user message (correction, nudge, "still on it?") carries no
# task context on its own. Below that size we resend a compact anchor so a
# follow-up can never orphan the task when server-side memory is weak.
_THIN_TAIL_CHARS = 500
_ANCHOR_CHARS = 2000


def _first_user_text(messages: list[dict[str, Any]], exclude_idx: int) -> str:
    """First substantive user message — the task anchor. '' when absent."""
    for i, message in enumerate(messages):
        if i == exclude_idx:
            continue
        if not isinstance(message, dict):
            continue
        if str(message.get("role") or "").lower() != "user":
            continue
        text = _render_message_content(message.get("content"))
        if len(text) >= 20:
            return text[:_ANCHOR_CHARS].strip()
    return ""


def _last_assistant_text(messages: list[dict[str, Any]], before_idx: int) -> str:
    """Most recent assistant turn before before_idx, compact. '' when absent."""
    for message in reversed(messages[:before_idx]):
        if not isinstance(message, dict):
            continue
        if str(message.get("role") or "").lower() != "assistant":
            continue
        text = _render_transcript([message]).strip()
        if text:
            return text[:_ANCHOR_CHARS].strip()
    return ""


def _format_incremental_prompt(
    messages: list[dict[str, Any]],
    model: str | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
) -> str:
    """Build the minimal prompt for a persistent ACP session.

    Always prepends the ACP role instructions, model hint, and tool
    definitions (via _build_system_sections) so OpenCode never loses
    its ACP context across turns — only its session message history is
    trusted to persist.

    - No tool roundtrip pending: return the system sections plus just the
      latest user text — the OpenCode session already holds everything
      before it.
    - Tool roundtrip pending (assistant tool_calls and/or tool results
      AFTER the latest user message): return the system sections plus a
      compact transcript of the tail so OpenCode sees what it called and
      what the tool returned.
    - Lone short follow-up ("thin tail"): the tail alone carries no task
      context, so a compact anchor (original request + latest progress) is
      prepended. The session already holds history; the anchor is bounded
      insurance against weak server-side memory.
    - No user message at all: return "" so the caller falls back to the
      full-conversation format.
    """
    last_user_idx = -1
    for i, message in enumerate(messages):
        if isinstance(message, dict) and str(message.get("role") or "").lower() == "user":
            last_user_idx = i
    if last_user_idx == -1:
        return ""
    tail = messages[last_user_idx:]
    if len(tail) == 1:
        tail_text = _render_message_content(tail[0].get("content"))
    else:
        tail_text = _render_transcript(tail)
    if not tail_text:
        return ""
    if len(tail) == 1 and len(tail_text) < _THIN_TAIL_CHARS:
        # Thin tail: lone short follow-up. Resend a compact anchor (original
        # request + latest progress) so the turn survives even if the
        # server's session memory is weak — otherwise the model coasts with
        # a placeholder ack, Hermes ends the turn, and the user must nudge.
        anchor: list[str] = []
        first_user = _first_user_text(messages, exclude_idx=last_user_idx)
        if first_user:
            anchor.append("Original request:\n" + first_user)
        last_progress = _last_assistant_text(messages, before_idx=last_user_idx)
        if last_progress:
            anchor.append("Latest progress:\n" + last_progress)
        if anchor:
            tail_text = "\n\n".join(anchor) + "\n\nLatest message:\n" + tail_text
    sections = _build_system_sections(model, tools, tool_choice)
    sections.append("Latest conversation:\n\n" + tail_text)
    sections.append("Continue the conversation from the latest user request.")
    return "\n\n".join(section.strip() for section in sections if section and section.strip())


def _render_message_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, dict):
        if "text" in content:
            return str(content.get("text") or "").strip()
        if "content" in content and isinstance(content.get("content"), str):
            return str(content.get("content") or "").strip()
        return json.dumps(content, ensure_ascii=True)
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item.strip())
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
        return "\n".join(parts).strip()
    return str(content).strip()


def _head_signature(messages: list[dict[str, Any]]) -> str:
    """Short fingerprint of the conversation head for compaction detection.

    Hermes auto-compact rewrites the head of ``messages`` (old turns replaced
    by a summary). The OpenCode backend still holds the pre-compact history,
    so any head rewrite means the backend must be reset or it keeps the full
    context. Comparing the first two messages' role + content prefix is enough
    to catch summary insertion, rewind, and new-conversation reuse.
    """
    bits: list[str] = []
    for message in (messages or [])[:2]:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "?").strip().lower()
        content = _render_message_content(message.get("content"))[:200]
        bits.append(f"{role}:{content}")
    return "|".join(bits)


_COMPACT_SUMMARY_MARKERS = (
    "conversation summary",
    "summary of the conversation",
    "previous conversation",
    "compacted",
    "context summar",
)


def _looks_like_compacted_summary(messages: list[dict[str, Any]]) -> bool:
    """Detect a Hermes-inserted compaction summary in the message head."""
    for message in (messages or [])[:3]:
        if not isinstance(message, dict):
            continue
        text = _render_message_content(message.get("content")).lower()
        if not text:
            continue
        if any(marker in text for marker in _COMPACT_SUMMARY_MARKERS):
            return True
    return False


def _build_openai_tool_call(
    *,
    call_id: str,
    name: str,
    arguments: str,
) -> ChatCompletionMessageToolCall:
    return ChatCompletionMessageToolCall(
        id=call_id,
        call_id=call_id,
        response_item_id=None,
        type="function",
        function=Function(name=name, arguments=arguments),
    )


def _completion_to_stream_chunks(completion: SimpleNamespace) -> list[SimpleNamespace]:
    choice = completion.choices[0]
    message = choice.message
    tool_call_deltas = None
    if message.tool_calls:
        tool_call_deltas = []
        for index, tool_call in enumerate(message.tool_calls):
            tool_call_deltas.append(
                SimpleNamespace(
                    index=index,
                    id=getattr(tool_call, "id", None),
                    type=getattr(tool_call, "type", "function"),
                    function=SimpleNamespace(
                        name=getattr(tool_call.function, "name", None),
                        arguments=getattr(tool_call.function, "arguments", None),
                    ),
                )
            )

    delta = SimpleNamespace(
        role="assistant",
        content=message.content or None,
        tool_calls=tool_call_deltas,
        reasoning_content=message.reasoning_content,
        reasoning=message.reasoning,
    )
    data_chunk = SimpleNamespace(
        choices=[
            SimpleNamespace(
                index=0,
                delta=delta,
                finish_reason=choice.finish_reason,
            )
        ],
        model=completion.model,
        usage=None,
    )
    usage_chunk = SimpleNamespace(
        choices=[],
        model=completion.model,
        usage=completion.usage,
    )
    return [data_chunk, usage_chunk]


def _extract_tool_calls_from_text(text: str) -> tuple[list[ChatCompletionMessageToolCall], str]:
    if not isinstance(text, str) or not text.strip():
        return [], ""

    extracted: list[ChatCompletionMessageToolCall] = []
    consumed_spans: list[tuple[int, int]] = []

    def _try_add_tool_call(raw_json: str) -> bool:
        try:
            obj = json.loads(raw_json)
        except Exception:
            return False
        if not isinstance(obj, dict):
            return False
        fn = obj.get("function")
        if not isinstance(fn, dict):
            return False
        fn_name = fn.get("name")
        if not isinstance(fn_name, str) or not fn_name.strip():
            return False
        fn_args = fn.get("arguments", "{}")
        if not isinstance(fn_args, str):
            fn_args = json.dumps(fn_args, ensure_ascii=False)
        call_id = obj.get("id")
        if not isinstance(call_id, str) or not call_id.strip():
            call_id = f"acp_call_{len(extracted)+1}"
        extracted.append(
            _build_openai_tool_call(
                call_id=call_id,
                name=fn_name.strip(),
                arguments=fn_args,
            )
        )
        return True

    def _try_add_opencode_call(block: str) -> bool:
        """Parse one opencode-native <tool_call>…</tool_call> block."""
        name_m = _OPENCODE_PARAM_NAME_RE.search(block)
        fn_name = name_m.group(1).strip() if name_m else ""
        if not fn_name:
            return False
        args_m = _OPENCODE_PARAM_ARGS_RE.search(block)
        fn_args = args_m.group(1).strip() if args_m else "{}"
        call_id = f"acp_call_{len(extracted)+1}"
        extracted.append(
            _build_openai_tool_call(
                call_id=call_id,
                name=fn_name,
                arguments=fn_args,
            )
        )
        return True

    # Pass 1: OpenAI JSON shape — <tool_call>{...}</tool_call>
    for m in _TOOL_CALL_BLOCK_RE.finditer(text):
        if _try_add_tool_call(m.group(1)):
            consumed_spans.append((m.start(), m.end()))

    # Pass 1b: bare OpenAI-shape JSON object without the wrapper tags
    if not extracted:
        for m in _TOOL_CALL_JSON_RE.finditer(text):
            if _try_add_tool_call(m.group(0)):
                consumed_spans.append((m.start(), m.end()))

    # Pass 2: opencode-native <parameter=name>/<parameter=arguments> XML.
    # Runs even when pass 1 found calls (a mixed transcript can have both).
    for m in _TOOL_CALL_OPENCODE_RE.finditer(text):
        if _try_add_opencode_call(m.group(1)):
            consumed_spans.append((m.start(), m.end()))

    if not consumed_spans:
        return extracted, text.strip()

    consumed_spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in consumed_spans:
        if not merged or start > merged[-1][1]:
            merged.append((start, end))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))

    parts: list[str] = []
    cursor = 0
    for start, end in merged:
        if cursor < start:
            parts.append(text[cursor:start])
        cursor = max(cursor, end)
    if cursor < len(text):
        parts.append(text[cursor:])

    cleaned = "\n".join(p.strip() for p in parts if p and p.strip()).strip()
    return extracted, cleaned


def _ensure_path_within_cwd(path_text: str, cwd: str) -> Path:
    candidate = Path(path_text)
    if not candidate.is_absolute():
        raise PermissionError("ACP file-system paths must be absolute.")
    resolved = candidate.resolve()
    root = Path(cwd).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise PermissionError(f"Path '{resolved}' is outside the session cwd '{root}'.") from exc
    return resolved


class _ACPChatCompletions:
    def __init__(self, client: "OpenCodeACPClient"):
        self._client = client

    def create(self, **kwargs: Any) -> Any:
        return self._client._create_chat_completion(**kwargs)


class _ACPChatNamespace:
    def __init__(self, client: "OpenCodeACPClient"):
        self.completions = _ACPChatCompletions(client)


class OpenCodeACPClient:
    """Minimal OpenAI-client-compatible facade for OpenCode ACP."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        default_headers: dict[str, str] | None = None,
        acp_command: str | None = None,
        acp_args: list[str] | None = None,
        acp_cwd: str | None = None,
        acp_model: str | None = None,
        command: str | None = None,
        args: list[str] | None = None,
        model: str | None = None,
        **_: Any,
    ):
        self.api_key = api_key or "opencode-acp"
        self.base_url = base_url or ACP_MARKER_BASE_URL
        self._default_headers = dict(default_headers or {})
        self._acp_command = acp_command or command or _resolve_command()
        self._acp_args = list(acp_args or args or _resolve_args())
        self._acp_cwd = str(Path(acp_cwd or os.getcwd()).resolve())
        # Model for this ACP session. Accepts acp_model (explicit),
        # model (from fallback chain / client_kwargs), or None (use
        # OpenCode's config default). Stored as "opencode/<name>" or
        # bare "<name>" — the bare form is passed to OpenCode via env.
        self._acp_model = (acp_model or model or "").strip() or None
        self.chat = _ACPChatNamespace(self)
        self.is_closed = False
        # ── Persistent session state ──
        self._proc: subprocess.Popen[str] | None = None
        self._proc_lock = threading.Lock()
        # OpenCode 2.x allows ONE active prompt per session; this client is
        # shared across threads via the module-level cache, so serialize the
        # model-switch + prompt region to keep concurrent completions from
        # interleaving on the same session.
        self._prompt_lock = threading.Lock()
        self._inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        self._stderr_tail: deque[str] = deque(maxlen=40)
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._next_id: int = 0
        self._session_id: str | None = None
        self._initialized: bool = False
        # The model the *openCode session* is actually running.  Read from
        # session/new configOptions (currentValue) after handshake, updated
        # whenever we apply a different model via session/set_config_option.
        self._session_model: str | None = None
        # Model catalog the session advertises (configOptions model options).
        self._model_catalog: list[str] = []
        # ── Hermes-side compaction tracking ──
        # Hermes auto-compact rewrites messages[] (count shrinks, head becomes
        # a summary) but the OpenCode backend keeps the full pre-compact
        # history. Without a reset the backend never actually compacts.
        self._last_msg_count: int | None = None
        self._last_head_sig: str | None = None

    def close(self) -> None:
        proc: subprocess.Popen[str] | None
        with self._proc_lock:
            proc = self._proc
            self._proc = None
            self._session_id = None
            self._initialized = False
            self._session_model = None
            self._last_msg_count = None
            self._last_head_sig = None
        self.is_closed = True
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _reset_backend_for_compaction(self) -> None:
        """Kill the ACP process so the next prompt starts a fresh session.

        Keeps ``is_closed`` False so the module-level cache keeps returning
        this client object. The next ``_run_prompt`` → ``_ensure_process``
        spawns a new process + ``session/new`` and the caller sends the FULL
        compacted transcript as a cold start — that is what makes the backend
        actually forget the pre-compact history.
        """
        proc: subprocess.Popen[str] | None
        with self._proc_lock:
            proc = self._proc
            self._proc = None
            self._session_id = None
            self._initialized = False
            self._session_model = None
            # NOTE: _last_msg_count / _last_head_sig are refreshed by the
            # caller after the reset so the compacted transcript becomes the
            # new baseline — do not clear them here.
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _create_chat_completion(
        self,
        *,
        model: str | None = None,
        messages: list[dict[str, Any]] | None = None,
        timeout: float | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        stream: bool = False,
        **_: Any,
    ) -> Any:
        # ── Hermes-side compaction detection ──
        # Hermes auto-compact rewrites messages[] (count shrinks, head becomes
        # a summary) but a persistent OpenCode session keeps the FULL
        # pre-compact history. Detect the rewrite and reset the backend so the
        # compacted transcript becomes a fresh cold-start session.
        current_count = len(messages or [])
        current_head = _head_signature(messages or [])
        compacted = False
        if self._initialized and self._session_id:
            if self._last_msg_count is not None:
                # Shrink by 4+ messages, or below 70% of the previous length.
                if current_count <= self._last_msg_count - 4 or (
                    self._last_msg_count > 10
                    and current_count < int(self._last_msg_count * 0.7)
                ):
                    compacted = True
                # Same length but head rewritten (rewind / summary swap).
                elif (
                    self._last_head_sig is not None
                    and current_head
                    and current_head != self._last_head_sig
                    and current_count <= self._last_msg_count
                ):
                    compacted = True
            if not compacted and _looks_like_compacted_summary(messages or []):
                # Fresh summary marker Hermes inserted — backend has never
                # seen it as a head rewrite target.
                compacted = True
            if compacted:
                self._reset_backend_for_compaction()
        # For persistent sessions (process already alive), send ONLY the
        # latest user message — OpenCode's session context has the rest.
        # For cold starts (or just-compacted resets), send the full transcript.
        if self._initialized and self._session_id:
            incremental = _format_incremental_prompt(
                messages or [],
                model=model,
                tools=tools,
                tool_choice=tool_choice,
            )
            if incremental:
                prompt_text = incremental
            else:
                # No user message found — fall back to full format.
                prompt_text = _format_messages_as_prompt(
                    messages or [],
                    model=model,
                    tools=tools,
                    tool_choice=tool_choice,
                )
        else:
            prompt_text = _format_messages_as_prompt(
                messages or [],
                model=model,
                tools=tools,
                tool_choice=tool_choice,
            )
        if timeout is None:
            _effective_timeout = _DEFAULT_TIMEOUT_SECONDS
        elif isinstance(timeout, (int, float)):
            _effective_timeout = float(timeout)
        else:
            _candidates = [
                getattr(timeout, attr, None)
                for attr in ("read", "write", "connect", "pool", "timeout")
            ]
            _numeric = [float(v) for v in _candidates if isinstance(v, (int, float))]
            _effective_timeout = max(_numeric) if _numeric else _DEFAULT_TIMEOUT_SECONDS

        # ── Mid-session model switch (fallback / /model) ──
        # If Hermes now wants a different model than the live session is
        # running, switch it in place via session/set_config_option.  This is
        # what keeps a 1:1 Hermes-session → OpenCode-session mapping across
        # fallback-model changes instead of spawning a fresh process.
        # V2 note: the value MUST be a catalog-exact "provider/model" id —
        # bare V1-style names and retired ids are rejected.  Resolve first;
        # an unresolvable request raises (Hermes then walks its fallback
        # chain) instead of silently running the previous model and burning
        # tokens on it.
        requested = (model or self._acp_model or "").strip() or None
        # V2 allows ONE active prompt per session — serialize the switch +
        # prompt region so concurrent completions on this shared client
        # cannot interleave on the same session.
        with self._prompt_lock:
            if (
                requested
                and self._initialized
                and self._session_id
                and _normalise_model(self._session_model) != _normalise_model(requested)
            ):
                resolved, suggestions = _resolve_catalog_model(
                    requested, self._model_catalog
                )
                if resolved is None:
                    raise _unresolved_model_error(requested, suggestions)
                try:
                    self._send_request(
                        "session/set_config_option",
                        {
                            "sessionId": self._session_id,
                            "configId": "model",
                            "value": resolved,
                        },
                        timeout_seconds=max(_effective_timeout, 60.0),
                    )
                    self._session_model = resolved
                except Exception as exc:
                    raise RuntimeError(
                        f"OpenCode ACP: switching session model to "
                        f"'{resolved}' failed: {exc}"
                    ) from exc
            elif requested and not self._initialized:
                # Cold start: remember the requested model; _ensure_process applies
                # it right after session/new.
                self._acp_model = requested

            response_text, reasoning_text, acp_usage = self._run_prompt(
                prompt_text,
                timeout_seconds=_effective_timeout,
            )

        tool_calls, cleaned_text = _extract_tool_calls_from_text(response_text)

        # Prefer the REAL token usage the ACP server reports in the
        # session/prompt result (opencode acp fills it in). Fall back to
        # character-based estimation only when it is absent.
        if acp_usage is not None:
            prompt_tokens = acp_usage["prompt_tokens"]
            completion_tokens = acp_usage["completion_tokens"]
            total_tokens = acp_usage["total_tokens"]
            cached_tokens = acp_usage["cached_tokens"]
        else:
            prompt_tokens = _estimate_tokens(prompt_text)
            completion_tokens = _estimate_tokens(cleaned_text) + _estimate_tokens(reasoning_text)
            total_tokens = prompt_tokens + completion_tokens
            cached_tokens = 0
        usage = SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            prompt_tokens_details=SimpleNamespace(cached_tokens=cached_tokens),
        )
        assistant_message = SimpleNamespace(
            content=cleaned_text,
            tool_calls=tool_calls,
            reasoning=reasoning_text or None,
            reasoning_content=reasoning_text or None,
            reasoning_details=None,
        )
        finish_reason = "tool_calls" if tool_calls else "stop"
        choice = SimpleNamespace(message=assistant_message, finish_reason=finish_reason)
        completion = SimpleNamespace(
            choices=[choice],
            usage=usage,
            model=model or "opencode-acp",
        )
        # New baseline: the backend now holds everything Hermes just sent
        # (full transcript on cold-start / post-compact reset, incremental tail
        # otherwise). Next turn's shrink/head-rewrite check compares against this.
        self._last_msg_count = current_count
        self._last_head_sig = current_head or None
        if stream:
            return _completion_to_stream_chunks(completion)
        return completion

    def _ensure_process(self, *, timeout_seconds: float) -> None:
        """Spawn opencode ACP process if not running; do handshake + session/new.

        The process persists across calls — this is what makes the 1:1
        Hermes-session → OpenCode-session mapping work.  If the process
        died mid-session, we respawn and re-initialize automatically.
        """
        with self._proc_lock:
            # Already alive and initialized — nothing to do.
            if self._proc is not None and self._proc.poll() is None and self._initialized:
                return

            # Tear down stale state if the process died.
            if self._proc is not None and self._proc.poll() is not None:
                self._proc = None
                self._initialized = False
                self._session_id = None

            # Alive but never finished initializing (e.g. a model apply failed
            # mid-handshake) — terminate it so we respawn cleanly instead of
            # leaking the old process and its reader threads alongside a fresh
            # spawn.
            if self._proc is not None and self._proc.poll() is None and not self._initialized:
                self._teardown_uninitialized_process()

            if self._initialized:
                return

            # ── Spawn ──
            try:
                from hermes_cli._subprocess_compat import windows_hide_flags
                proc = subprocess.Popen(
                    [self._acp_command] + self._acp_args,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True, encoding='utf-8', errors='replace',
                    bufsize=1,
                    cwd=self._acp_cwd,
                    env=_build_subprocess_env(model=self._acp_model),
                    creationflags=windows_hide_flags(),
                )
            except FileNotFoundError as exc:
                raise RuntimeError(
                    f"Could not start OpenCode ACP command '{self._acp_command}'. "
                    "Install OpenCode CLI or set HERMES_OPENCODE_ACP_COMMAND/OPENCODE_BIN."
                ) from exc

            if proc.stdin is None or proc.stdout is None:
                proc.kill()
                raise RuntimeError("OpenCode ACP process did not expose stdin/stdout pipes.")

            self._proc = proc
            self.is_closed = False

            # Reset per-process state.
            self._inbox = queue.Queue()
            self._stderr_tail = deque(maxlen=40)
            self._next_id = 0

            def _stdout_reader() -> None:
                if proc.stdout is None:
                    return
                for line in proc.stdout:
                    try:
                        self._inbox.put(json.loads(line))
                    except Exception:
                        self._inbox.put({"raw": line.rstrip("\n")})

            def _stderr_reader() -> None:
                if proc.stderr is None:
                    return
                for line in proc.stderr:
                    self._stderr_tail.append(line.rstrip("\n"))

            self._stdout_thread = threading.Thread(target=_stdout_reader, daemon=True)
            self._stderr_thread = threading.Thread(target=_stderr_reader, daemon=True)
            self._stdout_thread.start()
            self._stderr_thread.start()

            # ── ACP handshake ──
            self._send_request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {
                            "readTextFile": True,
                            "writeTextFile": True,
                        }
                    },
                    "clientInfo": {
                        "name": "hermes-agent",
                        "title": "Hermes Agent",
                        "version": "0.0.0",
                    },
                },
                timeout_seconds=timeout_seconds,
            )
            session = self._send_request(
                "session/new",
                {
                    "cwd": self._acp_cwd,
                    "mcpServers": [],
                },
                timeout_seconds=timeout_seconds,
            ) or {}
            self._session_id = str(session.get("sessionId") or "").strip()
            if not self._session_id:
                raise RuntimeError("OpenCode ACP did not return a sessionId.")

            # ── Capture the session's real model + model catalog ──
            # OpenCode resolves its model from config at startup; the
            # OPENCODE_MODEL env var is *not* authoritative for `opencode acp`
            # (session/new returns the config default regardless).  The
            # configOptions block lists the model select with currentValue
            # (what the session would run) and options (the model catalog).
            config_options = session.get("configOptions") or []
            model_option = next(
                (opt for opt in config_options if opt.get("id") == "model"),
                None,
            )
            self._model_catalog = [
                str(o.get("value") or "") for o in (model_option or {}).get("options") or []
                if o.get("value")
            ]
            self._session_model = str((model_option or {}).get("currentValue") or "").strip() or None

            # ── Apply the configured model if it differs from the default ──
            # session/set_config_option is the ONLY reliable lever (verified
            # live on opencode 1.18.20 and 2.6.4).  V2 validates the value
            # against the advertised catalog, so resolve to a catalog-exact
            # id first; a mismatch is a misconfiguration to surface, not to
            # paper over by silently running a different model.
            if self._acp_model and _normalise_model(self._session_model) != _normalise_model(self._acp_model):
                resolved, suggestions = _resolve_catalog_model(
                    self._acp_model, self._model_catalog
                )
                if resolved is None:
                    # Tear down the half-initialized process so a retry
                    # spawns cleanly instead of resurrecting it.
                    self._teardown_uninitialized_process()
                    raise _unresolved_model_error(self._acp_model, suggestions)
                try:
                    self._send_request(
                        "session/set_config_option",
                        {
                            "sessionId": self._session_id,
                            "configId": "model",
                            "value": resolved,
                        },
                        timeout_seconds=timeout_seconds,
                    )
                    self._session_model = resolved
                except Exception as exc:
                    self._teardown_uninitialized_process()
                    raise RuntimeError(
                        f"OpenCode ACP: applying configured model "
                        f"'{resolved}' failed: {exc}"
                    ) from exc

            self._initialized = True

    def _teardown_uninitialized_process(self) -> None:
        """Terminate a spawned-but-never-initialized ACP process.

        Called on cold-start model-application failures so the next
        _ensure_process() call respawns cleanly instead of adopting the
        half-initialized process (or leaking it).  Caller holds _proc_lock.
        """
        proc = self._proc
        self._proc = None
        self._session_id = None
        self._initialized = False
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _send_request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout_seconds: float,
        text_parts: list[str] | None = None,
        reasoning_parts: list[str] | None = None,
    ) -> Any:
        """Send a JSON-RPC request to the persistent ACP process."""
        proc = self._proc
        if proc is None or proc.poll() is not None:
            raise RuntimeError("OpenCode ACP process is not running.")
        if proc.stdin is None:
            raise RuntimeError("OpenCode ACP process stdin is closed.")

        self._next_id += 1
        request_id = self._next_id
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                msg = self._inbox.get(timeout=0.1)
            except queue.Empty:
                continue

            if self._handle_server_message(
                msg,
                process=proc,
                cwd=self._acp_cwd,
                text_parts=text_parts,
                reasoning_parts=reasoning_parts,
            ):
                continue

            if msg.get("id") != request_id:
                continue
            if "error" in msg:
                err = msg.get("error") or {}
                raise RuntimeError(
                    f"OpenCode ACP {method} failed: {err.get('message') or err}"
                )
            return msg.get("result")

        stderr_text = "\n".join(self._stderr_tail).strip()
        if proc.poll() is not None and stderr_text:
            raise RuntimeError(f"OpenCode ACP process exited early: {stderr_text}")
        raise TimeoutError(f"Timed out waiting for OpenCode ACP response to {method}.")

    def _run_prompt(self, prompt_text: str, *, timeout_seconds: float) -> tuple[str, str, dict[str, int] | None]:
        """Send a prompt and collect the response.  Process persists across calls.

        Returns (text, reasoning, usage) where usage is the real token usage
        the ACP server reported in the session/prompt result (None when the
        server did not include it).
        """
        self._ensure_process(timeout_seconds=timeout_seconds)
        try:
            text_parts: list[str] = []
            reasoning_parts: list[str] = []
            result = self._send_request(
                "session/prompt",
                {
                    "sessionId": self._session_id,
                    "prompt": [
                        {
                            "type": "text",
                            "text": prompt_text,
                        }
                    ],
                },
                timeout_seconds=timeout_seconds,
                text_parts=text_parts,
                reasoning_parts=reasoning_parts,
            ) or {}
            usage = _parse_acp_usage(result.get("usage"))
            return "".join(text_parts), "".join(reasoning_parts), usage
        except Exception as exc:
            # On any error, mark stale so next call respawns.
            self._initialized = False
            # V2: "Model unavailable" / "OpenCode Go is active" mean the id is
            # cataloged but not runnable with the user's current OpenCode
            # credentials/provider — make that actionable instead of surfacing
            # the bare internal error.
            augmented = _augment_prompt_error(exc, self._session_model)
            if augmented is not exc:
                raise augmented from exc
            raise

    def _handle_server_message(
        self,
        msg: dict[str, Any],
        *,
        process: subprocess.Popen[str],
        cwd: str,
        text_parts: list[str] | None,
        reasoning_parts: list[str] | None,
    ) -> bool:
        method = msg.get("method")
        if not isinstance(method, str):
            return False

        if method == "session/update":
            params = msg.get("params") or {}
            update = params.get("update") or {}
            kind = str(update.get("sessionUpdate") or "").strip()
            content = update.get("content") or {}
            chunk_text = ""
            if isinstance(content, dict):
                chunk_text = str(content.get("text") or "")
            if kind == "agent_message_chunk" and chunk_text and text_parts is not None:
                text_parts.append(chunk_text)
            elif kind == "agent_thought_chunk":
                if chunk_text and reasoning_parts is not None:
                    reasoning_parts.append(chunk_text)
                # reasoning_parts is None → caller didn't ask for reasoning;
                # drop silently (preserves old behavior).
            elif kind and chunk_text and text_parts is not None:
                # Unknown chunk type with text content — include it rather
                # than silently dropping.  Covers tool_call_chunk,
                # tool_result_chunk, and any future chunk types OpenCode
                # may add, so mid-stream content is never lost.
                text_parts.append(chunk_text)
            return True

        if process.stdin is None:
            return True

        message_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "session/request_permission":
            response = _permission_denied(message_id)
        elif method == "fs/read_text_file":
            try:
                path = _ensure_path_within_cwd(str(params.get("path") or ""), cwd)
                block_error = get_read_block_error(str(path))
                if block_error:
                    raise PermissionError(block_error)
                try:
                    content = path.read_text(encoding="utf-8")
                except FileNotFoundError:
                    content = ""
                line = params.get("line")
                limit = params.get("limit")
                if isinstance(line, int) and line > 1:
                    lines = content.splitlines(keepends=True)
                    start = line - 1
                    end = start + limit if isinstance(limit, int) and limit > 0 else None
                    content = "".join(lines[start:end])
                if content:
                    content = redact_sensitive_text(content, force=True)
                response = {
                    "jsonrpc": "2.0",
                    "id": message_id,
                    "result": {
                        "content": content,
                    },
                }
            except Exception as exc:
                response = _jsonrpc_error(message_id, -32602, str(exc))
        elif method == "fs/write_text_file":
            try:
                path = _ensure_path_within_cwd(str(params.get("path") or ""), cwd)
                denied = get_write_denied_error(str(path))
                if denied:
                    raise PermissionError(denied)
                if is_write_approval_required(str(path)):
                    raise PermissionError(
                        f"Write denied: '{path}' requires interactive approval "
                        "and cannot be written through the ACP file bridge."
                    )
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(str(params.get("content") or ""), encoding="utf-8")
                response = {
                    "jsonrpc": "2.0",
                    "id": message_id,
                    "result": None,
                }
            except Exception as exc:
                response = _jsonrpc_error(message_id, -32602, str(exc))
        else:
            response = _jsonrpc_error(
                message_id,
                -32601,
                f"ACP client method '{method}' is not supported by Hermes yet.",
            )

        process.stdin.write(json.dumps(response) + "\n")
        process.stdin.flush()
        return True


# ── Module-level client cache ──
# Maps (command, args_tuple, cwd) → live OpenCodeACPClient.
# Prevents Hermes from spawning a new opencode process on every turn.
# Model is deliberately NOT part of the key: a model switch (fallback chain
# or /model) reuses the same process + session and applies the new model
# in place via session/set_config_option — that is what keeps a true 1:1
# Hermes-session → OpenCode-session mapping across model changes.
_CLIENT_CACHE: dict[tuple[str, tuple[str, ...], str], OpenCodeACPClient] = {}
_CLIENT_CACHE_LOCK = threading.Lock()


def get_or_create_client(
    *,
    command: str | None = None,
    args: list[str] | None = None,
    cwd: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
) -> OpenCodeACPClient:
    """Return a cached OpenCodeACPClient or create a new one.

    The cache key is (command, args, cwd) — model is intentionally excluded.
    Switching models reuses the same process and applies the new model in
    place via ``session/set_config_option`` (see _create_chat_completion),
    so the session's history and OpenCode-native state survive the switch.
    """
    resolved_cmd = command or _resolve_command()
    resolved_args = tuple(args or _resolve_args())
    resolved_cwd = str(Path(cwd or os.getcwd()).resolve())

    key = (resolved_cmd, resolved_args, resolved_cwd)

    with _CLIENT_CACHE_LOCK:
        client = _CLIENT_CACHE.get(key)
        if client is not None and not client.is_closed:
            # Update the desired model so a cold-start / fallback request
            # picks up the latest requested model too.
            if model and client._acp_model != model:
                client._acp_model = model
            return client

    # Create outside the lock (avoid holding lock during import/init).
    client = OpenCodeACPClient(
        command=command,
        args=args,
        acp_cwd=cwd,
        model=model,
        api_key=api_key,
        base_url=base_url,
    )
    with _CLIENT_CACHE_LOCK:
        # Double-check: another thread may have created while we were.
        existing = _CLIENT_CACHE.get(key)
        if existing is not None and not existing.is_closed:
            client.close()
            return existing
        _CLIENT_CACHE[key] = client
    return client


def close_all_clients() -> int:
    """Terminate all cached ACP processes.  Call on agent teardown."""
    count = 0
    with _CLIENT_CACHE_LOCK:
        for client in _CLIENT_CACHE.values():
            try:
                client.close()
                count += 1
            except Exception:
                pass
        _CLIENT_CACHE.clear()
    return count


def probe_opencode_models(
    *,
    command: str | None = None,
    args: list[str] | None = None,
    cwd: str | None = None,
    timeout: float = 25.0,
) -> list[str]:
    """Discover the model catalog a real ``opencode acp`` server advertises.

    Spawns a short-lived ACP session, reads the ``model`` configOption's
    option list (the authoritative catalog the server itself validates
    ``session/set_config_option`` against), and tears the process down.
    Returns ``[]`` on any failure so callers can fall back to the CLI
    (``opencode models``) or static lists — never raises.
    """
    client: OpenCodeACPClient | None = None
    try:
        client = OpenCodeACPClient(
            command=command,
            args=args,
            acp_cwd=cwd,
        )
        client._ensure_process(timeout_seconds=timeout)  # noqa: SLF001
        return list(client._model_catalog)
    except Exception:
        return []
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


# Ensure lingering ACP processes are terminated when the Python process exits.
import atexit as _atexit
_atexit.register(close_all_clients)
