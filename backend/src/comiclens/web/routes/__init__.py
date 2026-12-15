"""FastAPI route modules for the ComicLens M4 HITL review console."""

from __future__ import annotations

from .workspace import router as workspace_router

__all__ = ["workspace_router"]
