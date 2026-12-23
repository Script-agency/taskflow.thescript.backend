class TaskflowError(Exception):
    """Базовая ошибка SDK."""


class UnauthorizedError(TaskflowError):
    """Неверный X-Extension-Token."""


class ApiError(TaskflowError):
    def __init__(self, status: int, body: str):
        super().__init__(f"Core API вернул {status}: {body[:200]}")
        self.status = status
