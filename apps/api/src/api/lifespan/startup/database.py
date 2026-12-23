from db.keepwarm import start_keep_warm
from fastapi import FastAPI


async def startup(app: FastAPI) -> None:
    """Start the opt-in database keep-warm ping (``DB_KEEPWARM_ENABLED``); nothing while it is off."""
    app.state.db_keep_warm = start_keep_warm()
