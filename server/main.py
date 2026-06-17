import logging
import os
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from server import config, db, scheduler
from server.routers import auth, digest, feed, items, search, settings, sources


BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"


def setup_logging():
    data_dir = Path(os.environ.get("DATA_DIR", "/data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = data_dir / "read-everything.log"

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)

    for handler in root_logger.handlers:
        if isinstance(handler, RotatingFileHandler) and handler.baseFilename == str(log_path):
            return

    handler = RotatingFileHandler(log_path, maxBytes=1024 * 1024, backupCount=3)
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root_logger.addHandler(handler)


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    app.state.config = config.load()
    db.init()
    app.state.scheduler = scheduler.start()
    app.state.fetch_task = None
    logging.getLogger(__name__).debug("Application startup complete")
    try:
        yield
    finally:
        scheduler.stop(app.state.scheduler)


app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.include_router(auth.router)
app.include_router(feed.router)
app.include_router(settings.router)
app.include_router(sources.router)
app.include_router(items.router)
app.include_router(digest.router)
app.include_router(search.router)


@app.get("/")
async def index():
    return RedirectResponse(url="/feed", status_code=303)


@app.get("/health")
async def health():
    return {"status": "ok"}
