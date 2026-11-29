"""Request and response format shared by the site's OpenAI workflows."""

import json
import os
import re
from pathlib import Path


MODEL = "gpt-6.2-sol"
URL = "https://api.openai.com/v1/responses"


class _FormatFailure(Exception):
    pass


class _Blocked(Exception):
    pass


def read_key():
    key = Path(os.getenv("OPENAI_API_KEY_FILE", "/run/secrets/openai_api_key")).read_text(encoding="utf-8").strip()
    if not key:
        raise ValueError("Missing OpenAI key")
    return key


def build_payload(name, schema, instructions, user_text, max_output_tokens):
    return {
        "model": MODEL,
        "store": False,
        "reasoning": {"effort": "medium"},
        "input": [{"role": "developer", "content": instructions},
                  {"role": "user", "content": user_text}],
        "text": {"format": {"type": "json_schema", "name": name, "strict": True, "schema": schema}},
        "max_output_tokens": max_output_tokens,
    }


def response_data(body):
    incomplete = body.get("incomplete_details")
    error = body.get("error")
    if ((isinstance(incomplete, dict) and incomplete.get("reason") == "content_filter") or
            (isinstance(error, dict) and error.get("code") == "content_filter")):
        raise _Blocked()
    output = body.get("output")
    if not isinstance(output, list):
        raise _FormatFailure()
    parts = []
    for item in output:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        content = item.get("content")
        if not isinstance(content, list) or any(not isinstance(part, dict) for part in content):
            raise _FormatFailure()
        for part in content:
            if part.get("type") == "refusal":
                raise _Blocked()
            if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                parts.append(part["text"])
    if body.get("status") != "completed" or not parts:
        raise _FormatFailure()
    try:
        return json.loads("".join(parts))
    except ValueError:
        raise _FormatFailure() from None


def audit_response(body, key):
    audit = {}
    for field, provider_field in (("response_id", "id"), ("model_version", "model")):
        value = body.get(provider_field)
        if isinstance(value, str) and key not in value and re.fullmatch(r"[A-Za-z0-9._:/-]{1,160}", value):
            audit[field] = value
    raw = body.get("usage")
    usage = {}
    if isinstance(raw, dict):
        for field in ("input_tokens", "output_tokens", "total_tokens"):
            usage[field] = raw.get(field)
        for group, field in (("input_tokens_details", "cached_tokens"), ("output_tokens_details", "reasoning_tokens")):
            detail = raw.get(group)
            if isinstance(detail, dict):
                usage[field] = detail.get(field)
    audit["usage"] = {name: value for name, value in usage.items()
                      if type(value) is int and 0 <= value < 1_000_000_000}
    return audit
