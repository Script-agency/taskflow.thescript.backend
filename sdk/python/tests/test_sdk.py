from taskflow_ext import EventHandler, Manifest, success, error, health

def test_event_with_valid_token():
    handler = EventHandler("secret")
    received = []

    handler.on("task.created", lambda event: received.append(event.event_id))

    status, result = handler.handle(
        {"X-Extension-Token": "secret"},
        {
            "eventId": "123",
            "eventType": "task.created",
            "timestamp": "2026-12-15T10:00:00Z",
            "payload": {},
        },
    )

    assert status == 200
    assert result["success"] is True
    assert received == ["123"]

def test_event_with_invalid_token():
    handler = EventHandler("secret")

    status, result = handler.handle(
        {},
        {
            "eventId": "123",
            "eventType": "task.created",
            "timestamp": "2026-12-15T10:00:00Z",
            "payload": {},
        },
    )

    assert status == 401
    assert result["success"] is False

def test_duplicate_event():
    handler = EventHandler("secret")
    handler.on("task.created", lambda event: None)

    headers = {"X-Extension-Token": "secret"}
    data = {
        "eventId": "123",
        "eventType": "task.created",
        "timestamp": "2026-12-15T10:00:00Z",
        "payload": {},
    }

    first_status, _ = handler.handle(headers, data)
    second_status, second_result = handler.handle(headers, data)

    assert first_status == 200
    assert second_status == 200
    assert second_result["duplicate"] is True

def test_manifest():
    manifest = Manifest(name="example", version="1.0.0")

    assert manifest.name == "example"
    assert manifest.version == "1.0.0"

def test_response_helpers():
    assert success({"message": "OK"})["success"] is True
    assert error("NOT_FOUND", "Not found")["success"] is False
    assert health()["data"]["status"] == "ok"