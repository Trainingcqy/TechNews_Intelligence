"""SSE event formatting for chat streaming responses."""

from __future__ import annotations

import json

from agent import Progress


def format_sse_event(event: str, data: dict) -> str:
    """Encode one SSE event payload."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def format_progress_event(event: Progress) -> str:
    return format_sse_event("progress", {"title": event.title, "detail": event.detail})
