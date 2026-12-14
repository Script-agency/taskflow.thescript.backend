class TaskflowSDKError(Exception):
    """Base exception for TASKFLOW SDK errors."""

class AuthenticationError(TaskflowSDKError):
    """Invalid or missing extension token."""

class APIError(TaskflowSDKError):
    """Error returned by TASKFLOW API."""

    def __init__(self, message: str, status_code: int = None):
        super().__init__(message)
        self.status_code = status_code

class ConnectionError(TaskflowSDKError):
    """Unable to connect to TASKFLOW CRM."""

class ValidationError(TaskflowSDKError):
    """Invalid event or request data."""