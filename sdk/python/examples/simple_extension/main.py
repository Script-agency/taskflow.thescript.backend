import logging
import time

import uvicorn
from fastapi import Depends, FastAPI
from taskflow_ext import EventPayload, events_router, health_router, require_token, success

NAME, VERSION = "simple-extension", "1.0.0"
logging.basicConfig(level=logging.INFO)


def handle(event: EventPayload) -> None:
    logging.info("Событие %s (%s)", event.eventType, event.eventId)


app = FastAPI()
app.include_router(health_router(NAME, VERSION))
app.include_router(events_router(handle))


@app.get(f"/api/ext/{NAME}/ping", dependencies=[Depends(require_token)])
def ping():
    return success({"pong": True}, NAME, VERSION, time.monotonic())


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8083)
