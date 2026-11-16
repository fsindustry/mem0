"""Sensitive switch adapter over the product's durable configuration cache."""

import threading
import uuid
from dataclasses import asdict, dataclass

from ksc_mem0_server.runtime_settings import ConfigCommitUnknown

from .errors import SensitiveConfigCommitUnknown, SensitiveError

PARAMETER = "SENSITIVE_FILTER_ENABLED"


@dataclass(frozen=True)
class ConfigSnapshot:
    status: int
    runtime_id: str
    config_revision: int
    source: str


class SensitiveRuntimeConfig:
    def __init__(self, settings):
        self.settings = settings
        self._lock = threading.Lock()
        self._runtime_id = str(uuid.uuid4())
        self._entry, self._snapshot = None, None

    def from_entry(self, entry):
        return ConfigSnapshot(int(entry.value), self._runtime_id, entry.revision, entry.source)

    def snapshot(self):
        try:
            entry = self.settings.get(PARAMETER)
        except Exception:
            raise SensitiveError("SENSITIVE_CONFIG_UNAVAILABLE") from None
        with self._lock:
            if entry is not self._entry:
                self._entry, self._snapshot = entry, self.from_entry(entry)
            return self._snapshot

    def read(self):
        try:
            entry = self.settings.store.load(self.settings.defaults)[PARAMETER]
        except Exception:
            raise SensitiveError("SENSITIVE_CONFIG_UNAVAILABLE") from None
        try:
            effective = self.snapshot()
        except SensitiveError:
            effective = None
        return {
            **self.describe(self.from_entry(entry)),
            "effective_status": effective.status if effective else None,
            "effective_config_revision": effective.config_revision if effective else None,
        }

    def update(self, status):
        if type(status) is not int or status not in (0, 1):
            raise SensitiveError("SENSITIVE_INVALID_STATUS", 400)
        try:
            entry, refreshed = self.settings.update(PARAMETER, bool(status))
        except ConfigCommitUnknown:
            raise SensitiveConfigCommitUnknown() from None
        except Exception:
            raise SensitiveError("SENSITIVE_CONFIG_UNAVAILABLE") from None
        return {
            **self.describe(self.from_entry(entry)),
            "cache_refreshed": refreshed,
            "cache_error": None if refreshed else "SENSITIVE_CONFIG_UNAVAILABLE",
            "message": "Sensitive filter configuration saved"
            if refreshed
            else "Configuration saved; cache reload required",
        }

    def describe(self, snapshot=None):
        return {
            "parameter": PARAMETER,
            "scope": "product",
            "persisted": True,
            "reload_interval_seconds": self.settings.interval,
            **asdict(snapshot or self.snapshot()),
        }
