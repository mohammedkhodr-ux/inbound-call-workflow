from db import dispose_engine
from fastapi import FastAPI

# Run after every other shutdown hook: they and the background tasks they stop (an outbox or
# notifications loop) query Postgres through the engine until they return. Disposed earlier, the
# engine would open a fresh pool for those queries that nothing closes.
order = -100


async def shutdown(app: FastAPI) -> None:
    keep_warm = getattr(app.state, "db_keep_warm", None)
    if keep_warm is not None:
        await keep_warm.stop()
    await dispose_engine()
