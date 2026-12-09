"""Single-loader full refresh and generation-checked publication; no expiry policy."""

import json
import logging
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib.resources import files
from types import MappingProxyType

from .errors import CommitUnknown, InvalidRules, SensitiveError
from .rules import (
    DEFINITIONS,
    fingerprint,
    matcher_definitions,
    rules_revision,
    validate_rows,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RuleSnapshot:
    rows: tuple
    compiled: object
    ruleset_version: str
    rules_revision: str
    generation: int
    verified_at: str
    checked_monotonic: float
    token_start: object

    @property
    def enabled(self):
        return tuple(r for r in self.rows if r["status"] and r["executable"] and not r["retired"])


class SensitiveRuleCache:
    def __init__(self, store, *, interval=30, clock=time.monotonic, dictionaries=None):
        if not 0 < interval < float("inf"):
            raise ValueError("Sensitive rule reload interval must be positive and finite")
        self.store, self.interval, self.clock = store, interval, clock
        self._loader, self._publication = threading.Lock(), threading.Lock()
        self._snapshot, self._generation, self._valid = None, 0, False
        self._last_error = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._lifecycle = threading.Lock()
        if dictionaries is None:
            try:
                dictionaries = json.loads(files(__package__).joinpath("data/dictionaries.json").read_text())
            except (OSError, ValueError):
                dictionaries = {}
        if not isinstance(dictionaries, dict):
            dictionaries = {}
        checked = {}
        for name in ("districts", "banks", "bank_lengths", "vendors"):
            values = dictionaries.get(name, {})
            if not isinstance(values, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in values.items()
            ):
                values = {}
            if name == "bank_lengths" and any(re.fullmatch(r"[0-9]{3,10}:1[3-9]", k) is None for k in values):
                values = {}
            checked[name] = MappingProxyType(dict(values))
        self.dictionaries = MappingProxyType(checked)
        self.ruleset_version = fingerprint(
            {
                "rules": [dict(r) for r in DEFINITIONS],
                "dictionaries": {k: dict(v) for k, v in self.dictionaries.items()},
            }
        )

    @contextmanager
    def loading(self):
        if not self._loader.acquire(timeout=5):
            raise SensitiveError()
        try:
            yield
        finally:
            self._loader.release()

    def snapshot(self):
        with self._publication:
            if not self._valid or self._snapshot is None:
                raise SensitiveError()
            return self._snapshot

    def _expected(self):
        with self._publication:
            return self._generation

    def _candidate(self, rows, expected, started, utc):
        rows = validate_rows(rows)
        compiled = {}
        prefixes = set()
        try:
            for row in rows:
                matchers = []
                for matcher in matcher_definitions(row):
                    prefixes.update(matcher.get("prefixes", ()))
                    if matcher.get("issuer_label_pattern"):
                        # Compile configured issuer names once per snapshot. The
                        # dictionaries and aliases both contribute to policy hashes.
                        names = (
                            set(self.dictionaries["banks"].values())
                            | set(self.dictionaries["bank_lengths"].values())
                            | set(matcher["issuer_aliases"])
                        ) - {"未知银行", ""}
                        bank_names = "|".join(re.escape(name) for name in sorted(names, key=lambda n: (-len(n), n)))
                        matcher = {
                            **matcher,
                            "issuer_label_pattern": matcher["issuer_label_pattern"].replace(
                                "{bank_names}", bank_names or r"(?!)"
                            ),
                        }
                    matchers.append(
                        MappingProxyType(
                            {
                                **matcher,
                                "prefixes": tuple(matcher.get("prefixes", ())),
                                "issuer_aliases": tuple(matcher.get("issuer_aliases", ())),
                                **{
                                    k: re.compile(matcher[k])
                                    for k in (
                                        "pattern",
                                        "fullmatch_pattern",
                                        "field_pattern",
                                        "label_pattern",
                                        "explanation_pattern",
                                        "issuer_label_pattern",
                                        "issuer_value_pattern",
                                        "generic_label_pattern",
                                        "generic_value_pattern",
                                    )
                                    if matcher.get(k)
                                },
                            }
                        )
                    )
                compiled[row["rule_id"]] = tuple(matchers)
            alternatives = "|".join(re.escape(p) for p in sorted(prefixes, key=lambda p: (-len(p), p)))
            token_start = re.compile(
                r"(?<![A-Za-z0-9_./+\-])(?:" + alternatives + r")[A-Za-z0-9_./+=\-]*" if alternatives else r"(?!)"
            )
        except re.error:
            raise InvalidRules() from None
        return RuleSnapshot(
            rows,
            MappingProxyType(compiled),
            self.ruleset_version,
            rules_revision(rows),
            expected + 1,
            utc,
            started,
            token_start,
        )

    def _publish(self, candidate, expected):
        with self._publication:
            if self._generation != expected:
                raise SensitiveError()
            changed = self._snapshot is None or self._snapshot.rules_revision != candidate.rules_revision
            self._snapshot, self._generation, self._valid = candidate, candidate.generation, True
            self._last_error = None
            return changed

    def invalidate(self, *, wake=True):
        with self._publication:
            self._valid = False
            self._generation += 1
        if wake:
            self._wake.set()

    def reload(self):
        with self.loading():
            expected = self._expected()
            started = self.clock()
            utc = datetime.now(timezone.utc).isoformat()
            try:
                candidate = self._candidate(self.store.load_rules(), expected, started, utc)
                changed = self._publish(candidate, expected)
                return self.describe_reload(candidate, changed)
            except InvalidRules:
                self.invalidate(wake=False)
                self._last_error = "SENSITIVE_POLICY_UNAVAILABLE"
                raise
            except Exception:
                self._last_error = "SENSITIVE_POLICY_UNAVAILABLE"
                raise SensitiveError() from None

    def update(self, updates):
        if not updates or len({u["rule_id"] for u in updates}) != len(updates):
            raise SensitiveError("SENSITIVE_INVALID_RULE_BATCH", 400)
        for item in updates:
            if type(item.get("status")) is not int or item["status"] not in (0, 1):
                raise SensitiveError("SENSITIVE_INVALID_STATUS", 400)
        with self.loading():
            expected = self._expected()
            try:
                with self.store.update_rules(updates) as rows:
                    candidate = self._candidate(rows, expected, self.clock(), datetime.now(timezone.utc).isoformat())
            except CommitUnknown:
                self.invalidate()
                raise
            except InvalidRules:
                self.invalidate()
                raise
            # Database commit is confirmed. Publication failure cannot undo it.
            try:
                self._publish(candidate, expected)
            except Exception:
                self.invalidate()
                return {
                    "updated": len(updates),
                    "persisted": True,
                    "cache_refreshed": False,
                    "rules_revision": candidate.rules_revision,
                    "cache_generation": None,
                    "cache_error": "SENSITIVE_POLICY_UNAVAILABLE",
                    "message": "Rules saved; cache reload required",
                }
            return {
                "updated": len(updates),
                "persisted": True,
                "cache_refreshed": True,
                "rules_revision": candidate.rules_revision,
                "cache_generation": candidate.generation,
                "cache_error": None,
                "message": "Rules updated successfully",
            }

    def describe_reload(self, snapshot, changed):
        return {
            "status": "reload_completed",
            "scope": "process",
            "cache_generation": snapshot.generation,
            "ruleset_version": snapshot.ruleset_version,
            "rules_revision": snapshot.rules_revision,
            "content_changed": changed,
            "verified_at": snapshot.verified_at,
            "reload_interval_seconds": self.interval,
        }

    def describe(self, snapshot=None):
        snapshot = snapshot or self.snapshot()
        return {
            "generation": snapshot.generation,
            "verified_at": snapshot.verified_at,
            "age_seconds": max(0, self.clock() - snapshot.checked_monotonic),
            "reload_interval_seconds": self.interval,
            "last_reload_error": self._last_error,
        }

    def start(self):
        with self._lifecycle:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="sensitive-rule-cache", daemon=True)
            self._thread.start()

    def _run(self):
        cleanup_at = self.clock() + 86400
        while not self._stop.is_set():
            self._wake.wait(self.interval)
            self._wake.clear()
            if self._stop.is_set():
                return
            try:
                self.reload()
            except Exception:
                logger.warning("Sensitive rules reload failed")
            if self.clock() >= cleanup_at:
                try:
                    self.store.cleanup()
                except Exception:
                    logger.warning("Sensitive record cleanup failed")
                cleanup_at = self.clock() + 86400

    def stop(self):
        self._stop.set()
        self._wake.set()

    def join(self, timeout=None):
        if self._thread:
            self._thread.join(timeout)

    def is_alive(self):
        return bool(self._thread and self._thread.is_alive())
