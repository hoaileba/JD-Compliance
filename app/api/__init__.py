"""API routers grouped by domain."""
from app.api.policies import router as policies_router
from app.api.postings import router as postings_router
from app.api.system import router as system_router
from app.api.tasks import router as tasks_router

ROUTERS = [
    system_router,
    postings_router,
    tasks_router,
    policies_router,
]

__all__ = [
    "ROUTERS",
    "policies_router",
    "postings_router",
    "system_router",
    "tasks_router",
]
