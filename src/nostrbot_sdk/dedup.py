"""Time-bounded deduplication set.

Used by NostrBot for two purposes:
  - EventDedup: keys are event_id_hex (str), default TTL 600s. Catches relay
    redelivery (the same event arriving multiple times via different relays
    or on reconnection).
  - ContentDedup: keys are (sender_hex, content_str) tuples, default TTL 30s.
    Catches the same DM arriving via both NIP-04 and NIP-17 (different event
    ids, same payload). Short TTL so legitimate retries after a failure
    still get through.

Both behaviors are the same generic class with different key types and TTLs.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Generic, Hashable, TypeVar

log = logging.getLogger(__name__)

K = TypeVar("K", bound=Hashable)


class Dedup(Generic[K]):
    """Time-bounded set: remember keys for `ttl_seconds`, drop older ones.

    Thread-unsafe but coroutine-safe in CPython (dict ops are atomic and we
    tolerate benign races on write).

    Expiry is enforced on every lookup: an entry older than the TTL is
    treated as absent even if it hasn't been pruned yet. Pruning (every
    `prune_every` calls to check_and_add) only bounds memory for
    long-running bots; it is not a correctness mechanism.
    """

    def __init__(
        self,
        ttl_seconds: float,
        prune_every: int = 50,
        state_path: str | Path | None = None,
    ) -> None:
        self._ttl = ttl_seconds
        self._prune_every = prune_every
        self._seen: dict[K, float] = {}
        self._call_count = 0
        #: Optional JSON file that makes the set survive a process restart.
        #: Only string keys are serialisable, so this is for the event-id
        #: dedup -- never the (sender, content) tuple dedup.
        self._state_path = Path(state_path).expanduser() if state_path else None
        #: True only when a previous process actually persisted state that we
        #: read back. A configured-but-absent file means this is a first run,
        #: so callers must not treat the set as authoritative history.
        self._restored_from_disk = False
        self._load()

    @property
    def restored_from_disk(self) -> bool:
        """Whether this set was rehydrated from a persisted state file.

        A fresh deployment has `state_path` configured but no file yet, so
        "dedup is persistent" is not the same as "dedup has history". Callers
        that relax a replay window on the strength of persistence must check
        this instead of `state_path is not None`.
        """
        return self._restored_from_disk

    def check_and_add(self, key: K) -> bool:
        """Atomic check-and-set.

        Returns True if `key` was already in the set (caller should skip).
        Returns False if `key` is new (now registered for future checks).
        """
        now = time.monotonic()
        self._call_count += 1
        if self._call_count >= self._prune_every:
            self._call_count = 0
            self._prune(now)
        ts = self._seen.get(key)
        if ts is not None and now - ts < self._ttl:
            return True
        self._seen[key] = now
        self._save()
        return False

    def forget(self, key: K) -> None:
        """Remove `key` if present. No-op otherwise.

        Useful when a handler fails: forget the entry so the user can retry
        without hitting the dedup. Calling sites typically wrap the handler
        in try/except and forget() on exception.
        """
        self._seen.pop(key, None)

    def _prune(self, now: float) -> None:
        cutoff = now - self._ttl
        stale = [k for k, ts in self._seen.items() if ts < cutoff]
        for k in stale:
            del self._seen[k]
        if stale:
            self._save()

    def _load(self) -> None:
        """Restore the set from `state_path`, dropping entries past the TTL.

        Ages are stored relative to save time, not as monotonic stamps, so a
        reboot does not make every entry look ancient (or future-dated).
        """
        if self._state_path is None:
            return
        try:
            raw = json.loads(self._state_path.read_text())
        except FileNotFoundError:
            return
        except Exception:
            log.warning("Could not read dedup state %s; starting empty",
                        self._state_path, exc_info=True)
            return
        now = time.monotonic()
        self._restored_from_disk = True
        restored = 0
        for key, age in raw.items():
            try:
                age = float(age)
            except (TypeError, ValueError):
                continue
            if 0 <= age < self._ttl:
                self._seen[key] = now - age
                restored += 1
        if restored:
            log.info("Restored %d dedup entries from %s", restored,
                     self._state_path)

    def _save(self) -> None:
        """Atomically persist the set. No-op without a `state_path`."""
        if self._state_path is None:
            return
        now = time.monotonic()
        payload = {k: now - ts for k, ts in self._seen.items()}
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_name(self._state_path.name + ".tmp")
            tmp.write_text(json.dumps(payload))
            os.replace(tmp, self._state_path)
        except Exception:
            log.warning("Could not persist dedup state %s", self._state_path,
                        exc_info=True)

    def __len__(self) -> int:
        return len(self._seen)

    def __contains__(self, key: K) -> bool:
        ts = self._seen.get(key)
        return ts is not None and time.monotonic() - ts < self._ttl
