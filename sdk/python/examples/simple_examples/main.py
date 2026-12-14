import os

from fastapi import FastAPI

from taskflow_ext import EventHandler, health
from taskflow_ext.events import create_events_router

app = FastAPI(title="TASKFLOW Simple Extension")

token = os.getenv("EXTENSION_TOKEN", "development-token")

events = EventHandler(extension_token=token)

@events.on("task.created")
def handle_task_created(event):
    print(f"New task event: {event.event_id}")

app.include_router(create_events_router(events))

@app.get("/health")
def health_check():
    return health()

@app.get("/api/test")
def test():
    return {
        "success": True,
        "data": {"message": "Hello from TASKFLOW extension"},
        "error": None,
        "meta": {},
    }