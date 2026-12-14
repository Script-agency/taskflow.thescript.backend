# TASKFLOW Python SDK

Python SDK for developing external TASKFLOW CRM extensions.

## Installation

From the repository root:

```bash
pip install -e sdk/python
```

## Usage

```python
from taskflow_ext import TaskflowClient

client = TaskflowClient(
    base_url="http://localhost:8080",
    extension_token="your-extension-token",
)

result = client.get(
    "/api/example",
    authorization="Bearer your-jwt-token",
)
```

## Event handling

```python
from taskflow_ext import EventHandler

handler = EventHandler("your-extension-token")

@handler.on("task.created")
def handle_task(event):
    print(event.event_id)
```

For a FastAPI endpoint, use `create_events_router` from
`taskflow_ext.events`.

## Response helpers

```python
from taskflow_ext import success, error, health

print(success({"message": "OK"}))
print(error("NOT_FOUND", "Resource not found"))
print(health())
```

## Requirements

- Python 3.9+
- requests
- Pydantic 2+





