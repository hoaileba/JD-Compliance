"""FastAPI application bootstrapper: lifespan, middleware, API routers, and Analyst UI."""
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app import services
from app.api import ROUTERS
from app.config import settings, setup_logging
from app.database import init_db, session_scope


@asynccontextmanager
async def lifespan(_: FastAPI):
    setup_logging("api")
    init_db()
    with session_scope() as session:
        services.seed_v1(session)
    yield


app = FastAPI(title="ALICE policy labeling", lifespan=lifespan)

origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins or ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _no_cache_ui(request, call_next):
    response = await call_next(request)
    if request.url.path in ("/", "/index.html", "/style.css", "/app.js"):
        response.headers["Cache-Control"] = "no-store"
    return response


for router in ROUTERS:
    app.include_router(router)

app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="ui")
