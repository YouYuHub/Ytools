"""Per-generation memory ownership for soft-stop / immediate-resend.

A worker can finish an old, cancelled generation after its replacement has
already started.  The two generations must never share mutable round state or
be allowed to evict one another from the session-manager cache.  A ContextVar
keeps the owning generation available to model tools and executor threads
without changing their public APIs; HTTP/read-only paths retain the old cache.
"""
from __future__ import annotations

from contextvars import ContextVar
from functools import wraps
from typing import Any


_SCOPE: ContextVar[dict[str, Any] | None] = ContextVar("ytools_generation_memory", default=None)


def _matches(entry: dict[str, Any] | None, session_id: str) -> bool:
    return bool(entry and entry.get("session_id") == session_id)


def scoped_chat_manager(session_id: str):
    entry = _SCOPE.get()
    return entry.get("chat") if _matches(entry, session_id) else None


def scoped_file_manager(session_id: str):
    entry = _SCOPE.get()
    return entry.get("file") if _matches(entry, session_id) else None


def isolate_generation_memory(function):
    """Give one generation exclusive chat/file managers for its whole lifetime.

    Both managers are deliberately outside the legacy session cache.  The
    existing cleanup calls inside a generation become no-ops for that private
    instance; an old generation's finally block cannot erase the new one's
    target_round, pending round, or file-memory state.
    """
    @wraps(function)
    async def _wrapped(tool_request, *args, **kwargs):
        # Imports are intentionally lazy: chat_factory imports chat_memory,
        # which in turn consults this small dependency-free module.
        from memory.chat_memory import ChatMemoryManager
        from memory.file_memory import FileMemoryManager

        raw_session_id = str(getattr(tool_request, "session_id", "default") or "default")
        # get_*_manager() authorizes the id before consulting this scope. Use
        # the same account-scoped resource key here; comparing the raw browser
        # id with that key silently bypassed isolation after login.
        from security.authorization import session as authorize_session
        session_id = authorize_session(raw_session_id)
        token = _SCOPE.set({
            "session_id": session_id,
            # Recovery is a lifecycle action, not a constructor side effect.
            # A replacement generation may overlap the old writer and must not
            # finalize the old .pending snapshot before its own round starts.
            "chat": ChatMemoryManager(session_id, recover_pending=False),
            "file": FileMemoryManager(session_id),
        })
        try:
            return await function(tool_request, *args, **kwargs)
        finally:
            _SCOPE.reset(token)

    return _wrapped
