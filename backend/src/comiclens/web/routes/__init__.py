"""FastAPI route modules for the ComicLens M4 HITL review console."""

from __future__ import annotations

from .editorial import router as editorial_router
from .workspace import router as workspace_router

__all__ = ["editorial_router", "workspace_router"]
