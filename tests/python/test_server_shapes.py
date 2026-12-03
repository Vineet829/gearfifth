"""Reply shapes that documented model servers send, through the real agent.

Each row names the server and the place its shape is documented (its API
documentation, or its public source where no page describes it). A change that
turns one of these into a failed task, a doubled request or a different saved
answer fails here. Rows 1 to 25 come from the V3 review of the B3 fixes; the rows
after them are the leads that review left open.
"""

import asyncio
import json

import httpx
import pytest

from gearfifth.config import default_config
from gearfifth.core import Agent
from gearfifth.providers.anthropic import AnthropicProvider
from gearfifth.providers.common import RetryPolicy
from gearfifth.providers.openai import OpenAiCompatProvider
from gearfifth.providers.responses import ResponsesProvider
from gearfifth.session import Session
from gearfifth.tools import ToolRegistry

READ = '{"path": "value.txt"}'
USAGE = {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}


def data(value, space=True):
    return (b"data: " if space else b"data:") + json.dumps(value).encode() + b"\n\n"


DONE = b"data: [DONE]\n\n"


def chunk(delta=None, finish=None, **extra):
    choice = {"index": 0, "delta": {} if delta is None else delta, "finish_reason": finish}
    return {"id": "c1", "object": "chat.completion.chunk", "choices": [choice], **extra}


def call(index=0, ident=None, name=None, arguments=None, **extra):
    function = {
        key: value for key, value in (("name", name), ("arguments", arguments)) if value is not None
    }
    part = {"index": index, **({"id": ident} if ident is not None else {}), **extra}
    return {**part, "function": function} if function else part


def text_stream(text):
    return (
        data(chunk({"role": "assistant", "content": ""}))
        + data(chunk({"content": text}))
        + data(chunk({}, "stop"))
        + data({"choices": [], "usage": USAGE})
        + DONE
    )


def named(*events):
    return b"".join(
        b"event: " + event["type"].encode() + b"\ndata: " + json.dumps(event).encode() + b"\n\n"
        for event in events
    )


def a_start(usage=None):
    message = {"id": "msg_1", "type": "message", "role": "assistant", "content": []}
    return {"type": "message_start", "message": {**message, "usage": usage or {"input_tokens": 10}}}


def a_block(index, block):
    return {"type": "content_block_start", "index": index, "content_block": block}


def a_delta(index, **delta):
    return {"type": "content_block_delta", "index": index, "delta": delta}


def a_stop(index):
    return {"type": "content_block_stop", "index": index}


def a_end(reason):
    return [
        {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]


def a_text(text):
    return named(
        a_start(),
        a_block(0, {"type": "text", "text": ""}),
        a_delta(0, type="text_delta", text=text),
        a_stop(0),
        *a_end("end_turn"),
    )


def r_message(text):
    return {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


R_CALL = {
    "type": "function_call",
    "id": "fc_1",
    "call_id": "call_r1",
    "name": "read",
    "arguments": READ,
    "status": "completed",
}


def r_text(text):
    return named(
        {"type": "response.output_text.delta", "output_index": 0, "delta": text},
        {"type": "response.output_item.done", "output_index": 0, "item": r_message(text)},
        {
            "type": "response.completed",
            "response": {"status": "completed", "output": [r_message(text)]},
        },
    )


FOLLOW_UP = {"chat": text_stream("done"), "anthropic": a_text("done"), "responses": r_text("done")}


def cut(*parts):
    """A chunked body that ends with the server process gone: the bytes, then the error."""
    return ("parts", parts)


# name, API, source, replies (the first request's, then later ones), expected outcome
SHAPES = [
    (
        "deepseek keep-alive comments, then the answer",
        "chat",
        "api-docs.deepseek.com/quick_start/rate_limit",
        [b": keep-alive\n\n: keep-alive\n\n" + text_stream("hello")],
        {"stop": "completed", "shown": "hello", "requests": 1},
    ),
    (
        "deepseek keep-alive comments, then a close before inference started",
        "chat",
        "api-docs.deepseek.com/quick_start/rate_limit",
        [b": keep-alive\n\n: keep-alive\n\n", b": keep-alive\n\n" + text_stream("answered")],
        {"stop": "completed", "shown": "answered", "requests": 2},
    ),
    (
        "openrouter processing comments; the usage chunk repeats finish_reason",
        "chat",
        "openrouter.ai/docs/api/reference/streaming",
        [
            b": OPENROUTER PROCESSING\n\n"
            + data(
                chunk(
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [call(0, "call_1", "read", "", type="function")],
                    }
                )
            )
            + data(
                chunk({"role": "assistant", "content": "", "tool_calls": [call(0, arguments=READ)]})
            )
            + data(chunk({"role": "assistant", "content": ""}, "tool_calls"))
            + data(chunk({"role": "assistant", "content": ""}, "tool_calls", usage=USAGE))
            + DONE
        ],
        {"stop": "completed", "tools": 1, "requests": 2},
    ),
    (
        "openrouter error after tokens, finish_reason error",
        "chat",
        "openrouter.ai/docs/api/reference/streaming",
        [
            data(chunk({"role": "assistant", "content": "Half an "}))
            + data(
                {
                    "error": {"code": 502, "message": "Provider disconnected unexpectedly"},
                    "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": "error"}],
                }
            )
            + DONE
        ],
        {
            "stop": "provider_error",
            "shown": "Half an ",
            "requests": 1,
            "error": "Provider disconnected unexpectedly. The part shown is kept",
        },
    ),
    (
        "ollama whole tool call in one chunk, reasoning field",
        "chat",
        "ollama docs/api/openai-compatibility.mdx",
        [
            data(chunk({"role": "assistant", "content": "", "reasoning": "I should read it."}))
            + data(chunk({"tool_calls": [call(0, "call_x1", "read", READ, type="function")]}))
            + data(chunk({}, "tool_calls"))
            + data({"choices": [], "usage": USAGE})
            + DONE
        ],
        {"stop": "completed", "tools": 1, "requests": 2},
    ),
    (
        "older ollama: two tool calls without index",
        "chat",
        "older ollama releases (known departure, no document page)",
        [
            data(
                chunk(
                    {
                        "tool_calls": [
                            {
                                "id": "a",
                                "type": "function",
                                "function": {"name": "read", "arguments": READ},
                            },
                            {
                                "id": "b",
                                "type": "function",
                                "function": {"name": "read", "arguments": '{"path": "other.txt"}'},
                            },
                        ]
                    }
                )
            )
            + data(chunk({}, "tool_calls"))
            + DONE
        ],
        {"stop": "completed", "tools": 2, "requests": 2},
    ),
    (
        "mlx-lm: role in every chunk, the tool call in the finish_reason chunk",
        "chat",
        "mlx_lm/server.py (generate_response, ToolCallFormatter)",
        [
            data(chunk({"role": "assistant", "reasoning": "Let me look."}))
            + data(
                chunk(
                    {
                        "role": "assistant",
                        "tool_calls": [call(0, "3f2c-uuid", "read", READ, type="function")],
                    },
                    "tool_calls",
                )
            )
            + data({"choices": [], "usage": USAGE})
            + DONE
        ],
        {"stop": "completed", "tools": 1, "requests": 2},
    ),
    (
        "vllm: tool header, then argument pieces, the last with finish_reason",
        "chat",
        "docs.vllm.ai features/reasoning_outputs; vLLM streaming tool parsers",
        [
            data(chunk({"role": "assistant", "content": ""}))
            + data(chunk({"reasoning": "Reading the file."}))
            + data(chunk({"tool_calls": [call(0, "chatcmpl-tool-1", "read", type="function")]}))
            + data(chunk({"tool_calls": [call(0, arguments='{"path": ')]}))
            + data(chunk({"tool_calls": [call(0, arguments='"value.txt"}')]}, "tool_calls"))
            + data({"choices": [], "usage": USAGE})
            + DONE
        ],
        {"stop": "completed", "tools": 1, "requests": 2},
    ),
    (
        "sglang and lm studio: later tool chunks with id, type and name null",
        "chat",
        "docs.sglang.io separate_reasoning; lmstudio.ai/docs/developer/openai-compat/tools",
        [
            data(chunk({"role": "assistant", "content": None, "reasoning_content": "Need it."}))
            + data(
                chunk(
                    {
                        "content": None,
                        "tool_calls": [call(0, "call_s1", "read", "", type="function")],
                    }
                )
            )
            + data(
                chunk(
                    {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": None,
                                "index": 0,
                                "type": None,
                                "function": {"name": None, "arguments": READ},
                            }
                        ],
                    }
                )
            )
            + data(chunk({"content": None}, "tool_calls", matched_stop=None))
            + data({"choices": [], "usage": {**USAGE, "prompt_tokens_details": None}})
            + DONE
        ],
        {"stop": "completed", "tools": 1, "requests": 2},
    ),
    (
        "llama.cpp: content null, reasoning_content, empty id later, timings",
        "chat",
        "llama.cpp tools/server/README.md, server-task.cpp",
        [
            data(chunk({"role": "assistant", "content": None}))
            + data(chunk({"reasoning_content": "Check value."}))
            + data(chunk({"tool_calls": [call(0, "abc123", "read", "", type="function")]}))
            + data(chunk({"tool_calls": [call(0, "", arguments=READ)]}))
            + data(chunk({}, "tool_calls"))
            + data({"choices": [], "usage": USAGE, "timings": {"predicted_n": 3}})
            + DONE
        ],
        {"stop": "completed", "tools": 1, "requests": 2},
    ),
    (
        "llama.cpp: an error object inside a 200 stream, numeric code",
        "chat",
        "llama.cpp tools/server/README.md (API errors)",
        [
            data(chunk({"content": "Partial"}))
            + data(
                {
                    "error": {
                        "code": 500,
                        "message": "Failed to parse tool call",
                        "type": "server_error",
                    }
                }
            )
        ],
        {
            "stop": "provider_error",
            "shown": "Partial",
            "requests": 1,
            "error": "Failed to parse tool call. The part shown is kept",
        },
    ),
    (
        "groq: usage under x_groq",
        "chat",
        "Groq stream description (x_groq)",
        [
            data(chunk({"role": "assistant", "content": ""}))
            + data(chunk({"content": "hello"}))
            + data(chunk({}, "stop", x_groq={"id": "req_1", "usage": USAGE}))
            + DONE
        ],
        {"stop": "completed", "shown": "hello", "requests": 1},
    ),
    (
        "groq: no finish_reason before [DONE]",
        "chat",
        "community.groq.com, Missing finish_reason in Streaming Responses (Nov 2025)",
        [data(chunk({"role": "assistant", "content": "hello"})) + DONE],
        {"stop": "completed", "shown": "hello", "requests": 1},
    ),
    (
        "data: with no space, and data:[DONE]",
        "chat",
        "the SSE specification",
        [
            data(chunk({"content": "hello"}), False)
            + data(chunk({}, "stop"), False)
            + b"data:[DONE]\n\n"
        ],
        {"stop": "completed", "shown": "hello", "requests": 1},
    ),
    (
        "tgi style: id and name repeated whole in every tool chunk",
        "chat",
        "Hugging Face TGI (known departure, no document page)",
        [
            data(
                chunk(
                    {
                        "role": "assistant",
                        "tool_calls": [call(0, "0", "read", '{"path": ', type="function")],
                    }
                )
            )
            + data(
                chunk(
                    {
                        "role": "assistant",
                        "tool_calls": [call(0, "0", "read", '"value.txt"}', type="function")],
                    }
                )
            )
            + data(chunk({}, "tool_calls"))
            + DONE
        ],
        {"stop": "completed", "tools": 1, "requests": 2},
    ),
    (
        "openai reference: refusal null, usage details",
        "chat",
        "platform.openai.com chat streaming reference",
        [
            data(chunk({"role": "assistant", "content": "", "refusal": None}))
            + data(chunk({"content": "hello"}))
            + data(chunk({}, "stop"))
            + data(
                {
                    "choices": [],
                    "usage": {
                        **USAGE,
                        "prompt_tokens_details": {"cached_tokens": 0},
                        "completion_tokens_details": {"reasoning_tokens": 0},
                    },
                }
            )
            + DONE
        ],
        {"stop": "completed", "shown": "hello", "requests": 1},
    ),
    (
        "a server that ignores stream: true, tool call without index",
        "chat",
        "B3-2 (servers that answer whole)",
        [
            (
                "json",
                {
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "w",
                                        "type": "function",
                                        "function": {"name": "read", "arguments": READ},
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": USAGE,
                },
            )
        ],
        {"stop": "completed", "tools": 1, "requests": 2},
    ),
    (
        "keep-alive comments only, on every request",
        "chat",
        "api-docs.deepseek.com/quick_start/rate_limit",
        [b": keep-alive\n\n"] * 3,
        {
            "stop": "provider_error",
            "requests": 3,
            "error": "after 3 attempts, the server closed the stream before it sent any event",
        },
    ),
    (
        "the server process stops in the middle of a chunked reply, after text",
        "chat",
        "any server that streams chunked (uvicorn, Go net/http)",
        [cut(data(chunk({"content": "Half of the answer"})))],
        {
            "stop": "provider_error",
            "shown": "Half of the answer",
            "requests": 1,
            "error": "was cut off after part of it arrived",
        },
    ),
    (
        "the same before any content",
        "chat",
        "any server that streams chunked (uvicorn, Go net/http)",
        [cut(data(chunk({"role": "assistant", "content": ""}))), text_stream("ok")],
        {"stop": "completed", "shown": "ok", "requests": 2},
    ),
    (
        "ollama /v1/messages: ping, thinking without signature, whole input in one delta",
        "anthropic",
        "ollama anthropic/anthropic.go; docs/api/anthropic-compatibility.mdx",
        [
            named(
                a_start({"input_tokens": 12, "output_tokens": 0}),
                {"type": "ping"},
                a_block(0, {"type": "thinking", "thinking": ""}),
                a_delta(0, type="thinking_delta", thinking="Read it."),
                a_stop(0),
                a_block(1, {"type": "text", "text": ""}),
                a_delta(1, type="text_delta", text="Reading."),
                a_stop(1),
                a_block(2, {"type": "tool_use", "id": "call_o", "name": "read", "input": {}}),
                a_delta(2, type="input_json_delta", partial_json=READ),
                a_stop(2),
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use"},
                    "usage": {"input_tokens": 0},
                },
                {"type": "message_stop"},
            )
        ],
        {"stop": "completed", "tools": 1, "requests": 2},
    ),
    (
        "llama.cpp /v1/messages: blocks open together, all closed at the end",
        "anthropic",
        "llama.cpp tools/server/server-task.cpp (to_json_anthropic_stream)",
        [
            named(
                a_start({"cache_read_input_tokens": 0, "input_tokens": 12, "output_tokens": 0}),
                a_block(0, {"type": "thinking", "thinking": ""}),
                a_delta(0, type="thinking_delta", thinking="Read it."),
                a_block(1, {"type": "text", "text": ""}),
                a_delta(1, type="text_delta", text="Reading."),
                a_block(2, {"type": "tool_use", "id": "abc", "name": "read"}),
                a_delta(2, type="input_json_delta", partial_json='{"path": '),
                a_delta(2, type="input_json_delta", partial_json='"value.txt"}'),
                a_delta(0, type="signature_delta", signature=""),
                a_stop(0),
                a_stop(1),
                a_stop(2),
                *a_end("tool_use"),
            )
        ],
        {"stop": "completed", "tools": 1, "requests": 2},
    ),
    (
        "anthropic reference: server tool blocks, citations_delta",
        "anthropic",
        "Anthropic Messages streaming reference",
        [
            named(
                a_start({"input_tokens": 10, "output_tokens": 1, "cache_read_input_tokens": None}),
                a_block(
                    0, {"type": "server_tool_use", "id": "srv", "name": "web_search", "input": {}}
                ),
                a_delta(0, type="input_json_delta", partial_json='{"query": "x"}'),
                a_stop(0),
                a_block(1, {"type": "web_search_tool_result", "tool_use_id": "srv", "content": []}),
                a_stop(1),
                a_block(2, {"type": "text", "text": "", "citations": None}),
                a_delta(2, type="text_delta", text="Found it."),
                a_delta(2, type="citations_delta", citation={"type": "web_search_result_location"}),
                a_stop(2),
                *a_end("end_turn"),
            )
        ],
        {"stop": "completed", "shown": "Found it.", "requests": 1},
    ),
    (
        "anthropic whole reply (ollama's shape: thinking without signature)",
        "anthropic",
        "ollama anthropic/anthropic.go (ToMessagesResponse)",
        [
            (
                "json",
                {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "Read it."},
                        {"type": "text", "text": "Reading."},
                        {
                            "type": "tool_use",
                            "id": "w",
                            "name": "read",
                            "input": {"path": "value.txt"},
                        },
                    ],
                    "stop_reason": "tool_use",
                    "usage": {"input_tokens": 3, "output_tokens": 4},
                },
            )
        ],
        {"stop": "completed", "tools": 1, "requests": 2},
    ),
    (
        "openai responses reference order, sequence numbers, arguments done",
        "responses",
        "platform.openai.com Responses streaming reference",
        [
            named(
                {
                    "type": "response.created",
                    "sequence_number": 0,
                    "response": {"status": "in_progress", "output": []},
                },
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {"type": "reasoning", "summary": []},
                },
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": "Read."}],
                        "encrypted_content": "e",
                    },
                },
                {
                    "type": "response.output_item.added",
                    "output_index": 1,
                    "item": {"type": "message", "content": []},
                },
                {
                    "type": "response.content_part.added",
                    "output_index": 1,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": ""},
                },
                {
                    "type": "response.output_text.delta",
                    "output_index": 1,
                    "content_index": 0,
                    "delta": "Reading ",
                },
                {
                    "type": "response.output_text.delta",
                    "output_index": 1,
                    "content_index": 0,
                    "delta": "the file.",
                },
                {
                    "type": "response.output_text.done",
                    "output_index": 1,
                    "content_index": 0,
                    "text": "Reading the file.",
                },
                {
                    "type": "response.output_item.done",
                    "output_index": 1,
                    "item": r_message("Reading the file."),
                },
                {
                    "type": "response.output_item.added",
                    "output_index": 2,
                    "item": {**R_CALL, "arguments": "", "status": "in_progress"},
                },
                {
                    "type": "response.function_call_arguments.delta",
                    "output_index": 2,
                    "item_id": "fc_1",
                    "delta": '{"path": ',
                },
                {
                    "type": "response.function_call_arguments.delta",
                    "output_index": 2,
                    "item_id": "fc_1",
                    "delta": '"value.txt"}',
                },
                {
                    "type": "response.function_call_arguments.done",
                    "output_index": 2,
                    "item_id": "fc_1",
                    "arguments": READ,
                },
                {"type": "response.output_item.done", "output_index": 2, "item": R_CALL},
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "output": [r_message("Reading the file."), R_CALL],
                        "usage": {
                            "input_tokens": 9,
                            "output_tokens": 9,
                            "input_tokens_details": {"cached_tokens": 0},
                        },
                    },
                },
            )
        ],
        {"stop": "completed", "tools": 1, "requests": 2},
    ),
    (
        "ollama /v1/responses: a function call finished only in response.completed",
        "responses",
        "ollama openai/responses.go",
        [
            named(
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {**R_CALL, "arguments": ""},
                },
                {
                    "type": "response.function_call_arguments.delta",
                    "output_index": 0,
                    "delta": READ,
                },
                {
                    "type": "response.completed",
                    "response": {"status": "completed", "output": [R_CALL]},
                },
            )
        ],
        {"stop": "completed", "tools": 1, "requests": 2},
    ),
    # The leads of the V3 review.
    (
        "llama.cpp /v1/messages: the final chunk starts its open text block again",
        "anthropic",
        "llama.cpp server-task.cpp: the final result's to_json_anthropic_stream keeps its own "
        "text_block_started, so a final text diff starts the block again",
        [
            named(
                a_start(),
                a_block(0, {"type": "text", "text": ""}),
                a_delta(0, type="text_delta", text="The answer is"),
                a_block(0, {"type": "text", "text": ""}),
                a_delta(0, type="text_delta", text=" 4"),
                a_stop(0),
                *a_end("end_turn"),
            )
        ],
        {"stop": "completed", "shown": "The answer is 4", "requests": 1},
    ),
    (
        "llama.cpp /v1/messages: the final chunk starts its open tool block again",
        "anthropic",
        "llama.cpp server-task.cpp: the final result keeps its own tool_calls_started",
        [
            named(
                a_start(),
                a_block(0, {"type": "tool_use", "id": "abc", "name": "read", "input": {}}),
                a_delta(0, type="input_json_delta", partial_json='{"path": '),
                a_block(0, {"type": "tool_use", "id": "abc", "name": "read", "input": {}}),
                a_delta(0, type="input_json_delta", partial_json='"value.txt"}'),
                a_stop(0),
                *a_end("tool_use"),
            )
        ],
        {"stop": "completed", "tools": 1, "requests": 2},
    ),
    (
        "mistral reasoning models: delta.content as a list of thinking and text parts",
        "chat",
        "docs.mistral.ai/capabilities/reasoning (content is a list of chunks; streamed in three phases)",
        [
            data(
                chunk(
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": [{"type": "text", "text": "Hmm."}]}
                        ],
                    }
                )
            )
            + data(
                chunk(
                    {
                        "content": [
                            {"type": "thinking", "thinking": [{"type": "text", "text": " Done."}]},
                            {"type": "text", "text": "The answer"},
                        ]
                    }
                )
            )
            + data(chunk({"content": " is 4."}))
            + data(chunk({}, "stop"))
            + DONE
        ],
        {"stop": "completed", "shown": "The answer is 4.", "requests": 1},
    ),
    (
        "mistral reasoning models: a whole reply with a list of parts",
        "chat",
        "docs.mistral.ai/capabilities/reasoning",
        [
            (
                "json",
                {
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {
                                        "type": "thinking",
                                        "thinking": [{"type": "text", "text": "Hmm."}],
                                    },
                                    {"type": "text", "text": "Four."},
                                ],
                            },
                        }
                    ],
                },
            )
        ],
        {"stop": "completed", "shown": "Four.", "requests": 1},
    ),
    (
        "responses: the finished text differs from the streamed text by trailing whitespace",
        "responses",
        "no documented server; accepted because the meaning is unchanged",
        [
            named(
                {"type": "response.output_text.delta", "output_index": 0, "delta": "hello\n"},
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": r_message("hello"),
                },
                {
                    "type": "response.completed",
                    "response": {"status": "completed", "output": [r_message("hello")]},
                },
            )
        ],
        {"stop": "completed", "shown": "hello\n", "requests": 1},
    ),
    (
        "vllm /v1/responses: reasoning_text deltas, sequence_number -1, extra fields in a call item",
        "responses",
        "vllm entrypoints/openai/responses/streaming_events.py (emit_* functions)",
        [
            named(
                {
                    "type": "response.created",
                    "sequence_number": -1,
                    "response": {"status": "in_progress", "output": []},
                },
                {
                    "type": "response.output_item.added",
                    "sequence_number": -1,
                    "output_index": 0,
                    "item": {
                        "type": "reasoning",
                        "id": "rs_1",
                        "summary": [],
                        "status": "in_progress",
                    },
                },
                {
                    "type": "response.content_part.added",
                    "sequence_number": -1,
                    "output_index": 0,
                    "item_id": "rs_1",
                    "content_index": 0,
                    "part": {"text": "", "type": "reasoning_text"},
                },
                {
                    "type": "response.reasoning_text.delta",
                    "sequence_number": -1,
                    "item_id": "rs_1",
                    "output_index": 0,
                    "content_index": 0,
                    "delta": "Read it.",
                },
                {
                    "type": "response.reasoning_text.done",
                    "sequence_number": -1,
                    "item_id": "rs_1",
                    "output_index": 0,
                    "content_index": 0,
                    "text": "Read it.",
                },
                {
                    "type": "response.output_item.done",
                    "sequence_number": -1,
                    "output_index": 0,
                    "item": {
                        "type": "reasoning",
                        "id": "rs_1",
                        "summary": [],
                        "status": "completed",
                        "content": [{"text": "Read it.", "type": "reasoning_text"}],
                    },
                },
                {
                    "type": "response.output_item.added",
                    "sequence_number": -1,
                    "output_index": 1,
                    "item": {
                        "type": "message",
                        "id": "msg_1",
                        "role": "assistant",
                        "content": [],
                        "status": "in_progress",
                    },
                },
                {
                    "type": "response.content_part.added",
                    "sequence_number": -1,
                    "output_index": 1,
                    "item_id": "msg_1",
                    "content_index": 0,
                    "part": {"type": "output_text", "text": "", "annotations": [], "logprobs": []},
                },
                {
                    "type": "response.output_text.delta",
                    "sequence_number": -1,
                    "content_index": 0,
                    "output_index": 1,
                    "item_id": "msg_1",
                    "delta": "Reading.",
                    "logprobs": [],
                },
                {
                    "type": "response.output_text.done",
                    "sequence_number": -1,
                    "output_index": 1,
                    "content_index": 0,
                    "text": "Reading.",
                    "logprobs": [],
                    "item_id": "msg_1",
                },
                {
                    "type": "response.output_item.done",
                    "sequence_number": -1,
                    "output_index": 1,
                    "item": {**r_message("Reading."), "id": "msg_1"},
                },
                {
                    "type": "response.output_item.added",
                    "sequence_number": -1,
                    "output_index": 2,
                    "item": {
                        "name": "read",
                        "type": "function_call",
                        "id": "fc_1",
                        "call_id": "call_v1",
                        "arguments": "",
                        "status": "in_progress",
                    },
                },
                {
                    "type": "response.function_call_arguments.delta",
                    "item_id": "fc_1",
                    "delta": READ,
                    "output_index": 2,
                    "sequence_number": -1,
                },
                {
                    "type": "response.function_call_arguments.done",
                    "arguments": READ,
                    "name": "read",
                    "item_id": "fc_1",
                    "output_index": 2,
                    "sequence_number": -1,
                },
                {
                    "type": "response.output_item.done",
                    "sequence_number": -1,
                    "output_index": 2,
                    "item": {
                        "type": "function_call",
                        "arguments": READ,
                        "name": "read",
                        "id": "fc_1",
                        "output_index": 2,
                        "sequence_number": -1,
                        "call_id": "call_v1",
                        "status": "completed",
                    },
                },
                {
                    "type": "response.completed",
                    "sequence_number": -1,
                    "response": {
                        "status": "completed",
                        "output": [],
                        "usage": {
                            "input_tokens": 9,
                            "output_tokens": 4,
                            "input_tokens_details": {"cached_tokens": 0},
                            "output_tokens_details": {"reasoning_tokens": 2},
                        },
                    },
                },
            )
        ],
        {"stop": "completed", "tools": 1, "requests": 2},
    ),
    (
        "sglang /v1/responses: phase final_answer, logprobs null, usage in the Responses shape",
        "responses",
        "sglang srt/entrypoints/openai/serving_responses.py; protocol.py (ResponsesResponse usage)",
        [
            named(
                {
                    "type": "response.created",
                    "sequence_number": 0,
                    "response": {"status": "in_progress", "output": []},
                },
                {
                    "type": "response.in_progress",
                    "sequence_number": 1,
                    "response": {"status": "in_progress", "output": []},
                },
                {
                    "type": "response.output_item.added",
                    "sequence_number": 2,
                    "output_index": 0,
                    "item": {
                        "type": "message",
                        "id": "msg_s",
                        "role": "assistant",
                        "content": [],
                        "status": "in_progress",
                    },
                },
                {
                    "type": "response.output_text.delta",
                    "sequence_number": 3,
                    "content_index": 0,
                    "output_index": 0,
                    "item_id": "msg_s",
                    "delta": "Four",
                    "logprobs": [],
                },
                {
                    "type": "response.output_text.delta",
                    "sequence_number": 4,
                    "content_index": 0,
                    "output_index": 0,
                    "item_id": "msg_s",
                    "delta": ".",
                    "logprobs": [],
                },
                {
                    "type": "response.output_text.done",
                    "sequence_number": 5,
                    "output_index": 0,
                    "content_index": 0,
                    "text": "Four.",
                    "logprobs": [],
                    "item_id": "msg_s",
                },
                {
                    "type": "response.output_item.done",
                    "sequence_number": 6,
                    "output_index": 0,
                    "item": {
                        "id": "msg_s",
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Four.",
                                "annotations": [],
                                "logprobs": None,
                            }
                        ],
                        "status": "completed",
                        "phase": "final_answer",
                    },
                },
                {
                    "type": "response.completed",
                    "sequence_number": 7,
                    "response": {
                        "status": "completed",
                        "output": [
                            {
                                "id": "msg_s",
                                "type": "message",
                                "role": "assistant",
                                "content": [
                                    {
                                        "type": "output_text",
                                        "text": "Four.",
                                        "annotations": [],
                                        "logprobs": None,
                                    }
                                ],
                                "status": "completed",
                                "phase": "final_answer",
                            }
                        ],
                        "usage": {
                            "input_tokens": 9,
                            "input_tokens_details": {"cached_tokens": 0},
                            "output_tokens": 2,
                            "output_tokens_details": {"reasoning_tokens": 0},
                            "total_tokens": 11,
                        },
                    },
                },
            )
        ],
        {"stop": "completed", "shown": "Four.", "requests": 1},
    ),
]


def provider(api, transport):
    retry = RetryPolicy(max_attempts=3, base_delay=0, max_delay=0)
    if api == "chat":
        return OpenAiCompatProvider(
            "openai-compatible",
            "http://127.0.0.1:9/v1",
            None,
            "m",
            retry=retry,
            transport=transport,
        )
    if api == "anthropic":
        return AnthropicProvider(
            None, "m", base_url="http://127.0.0.1:9", retry=retry, transport=transport
        )
    return ResponsesProvider(
        "openai-responses", "http://127.0.0.1:9/v1", None, "m", retry=retry, transport=transport
    )


def response(reply):
    if isinstance(reply, tuple) and reply[0] == "json":
        return httpx.Response(200, headers={"content-type": "application/json"}, json=reply[1])
    if isinstance(reply, tuple) and reply[0] == "parts":

        async def body():
            for part in reply[1]:
                yield part
            raise httpx.RemoteProtocolError(
                "peer closed connection without sending complete message body (incomplete chunked read)"
            )

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body())
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=reply)


@pytest.mark.parametrize(
    ("api", "replies", "expected"),
    [
        pytest.param(api, replies, expected, id=f"{name} [{source}]")
        for name, api, source, replies, expected in SHAPES
    ],
)
def test_a_documented_server_shape_works(tmp_path, api, replies, expected):
    sent = []

    async def respond(request):
        sent.append(request)
        return response(replies[len(sent) - 1] if len(sent) <= len(replies) else FOLLOW_UP[api])

    workspace, home = tmp_path / "project", tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    (workspace / "value.txt").write_text("hello\n")
    (workspace / "other.txt").write_text("other\n")
    config = default_config()
    config.update(mode="build", home=str(home))
    session = Session(home / "sessions")
    emitted = []
    agent = Agent(
        config,
        workspace,
        provider(api, httpx.MockTransport(respond)),
        ToolRegistry(workspace, config),
        session,
        emitted.append,
        lambda request: True,
    )
    try:
        report = asyncio.run(agent.run_task("read value.txt"))
    finally:
        agent.close()
        session.close()
    kinds = [event["kind"] for event in session.events]
    shown, first = "", None
    for item in emitted:
        if item.get("type") == "assistant_delta":
            shown += item["text"]
        elif item.get("kind", {}).get("type") in {"assistant_message", "error", "turn_ended"}:
            break
    replies_saved = [kind["content"] for kind in kinds if kind["type"] == "assistant_message"]
    first = replies_saved[0] if replies_saved else []
    saved = "".join(block.get("text", "") for block in first if block["type"] == "text")
    errors = [kind["error"]["message"] for kind in kinds if kind["type"] == "error"]
    ran = [
        kind
        for kind in kinds
        if kind["type"] == "tool_finished" and kind["result"]["status"] == "success"
    ]
    assert report["stop"] == expected["stop"], errors
    assert len(sent) == expected["requests"]
    assert saved.replace("(no answer)", "") == shown
    assert len(ran) == expected.get("tools", 0)
    if "shown" in expected:
        assert shown == expected["shown"]
    if "error" in expected:
        assert any(expected["error"] in message for message in errors), errors
    else:
        assert not errors
