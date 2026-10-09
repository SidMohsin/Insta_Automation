class SyncError(Exception):
    """Base class. Messages must never contain secrets."""


class ConfigError(SyncError):
    pass


class MetaApiError(SyncError):
    def __init__(self, message, *, code=None, subcode=None, kind="api", status=None):
        super().__init__(message)
        self.code = code
        self.subcode = subcode
        self.kind = kind  # invalid_token | permission | rate_limit | invalid_param | network | api
        self.status = status


class SheetsError(SyncError):
    def __init__(self, message, *, status=None, kind="api"):
        super().__init__(message)
        self.status = status
        self.kind = kind  # api_disabled | not_found | permission | header_mismatch | network | api
