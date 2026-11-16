"""Controlled errors never contain user content or database exception strings."""


class SensitiveError(Exception):
    def __init__(self, code="SENSITIVE_POLICY_UNAVAILABLE", status=503, *, request_id=None):
        self.code, self.status, self.request_id = code, status, request_id
        super().__init__(code)


class InvalidRules(SensitiveError):
    pass


class CommitUnknown(SensitiveError):
    pass


class SensitiveConfigCommitUnknown(SensitiveError):
    pass
