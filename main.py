import asyncio
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI

import database
import core
import portal_routes
import admin_routes
import olt_routes
import settings_routes

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("billing_app")


async def _expiry_scheduler_loop():
    while True:
        try:
            await asyncio.to_thread(core.check_expired_users_task)
            await asyncio.to_thread(core.auto_sync_olt_links_task)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Expiry scheduler loop error: {e}")
        await asyncio.sleep(300)


@asynccontextmanager
async def lifespan(app: FastAPI):
    database.init_db()
    core.get_webhook_secret()
    logger.info(f"Database initialized (PostgreSQL={database.IS_POSTGRES}).")
    expiry_task = asyncio.create_task(_expiry_scheduler_loop())
    try:
        yield
    finally:
        expiry_task.cancel()
        try:
            await expiry_task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="ISP Billing, MikroTik & OLT Automation", lifespan=lifespan)

app.include_router(portal_routes.router)
app.include_router(admin_routes.router)
app.include_router(olt_routes.router)
app.include_router(settings_routes.router)
