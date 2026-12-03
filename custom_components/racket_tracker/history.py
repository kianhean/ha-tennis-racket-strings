"""Persistent restring history for a single racket."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from datetime import date
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_COST,
    ATTR_DATE,
    ATTR_HOURS,
    ATTR_IMAGE,
    ATTR_IMAGE_URL,
    DOMAIN,
    SIGNAL_UPDATED,
    STORAGE_VERSION,
)
from .due import Due, next_due
from .images import image_url
from .tension import PlaySettings, play_settings


def with_image_url(hass: HomeAssistant, record: dict[str, Any]) -> dict[str, Any]:
    """Copy of a record with a signed, short-lived photo URL added.

    Each signing gives a new URL, so a replaced photo never comes from the cache.
    """
    out = dict(record)
    out[ATTR_IMAGE_URL] = image_url(hass, record.get(ATTR_IMAGE))
    return out


def new_restring_id() -> str:
    """Generate a short unique restring id."""
    return uuid.uuid4().hex[:12]


class RacketHistory:
    """Holds and persists the restring history of one racket."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialize the history store."""
        self.hass = hass
        self.entry_id = entry_id
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}"
        )
        self.restrings: list[dict[str, Any]] = []
        # Logged play sessions: {id, created, date, hours, notes?, session_type?, surface?}, by date
        self.sessions: list[dict[str, Any]] = []
        # Stored tension measurements: {id, created, date, tension, restring_id, tool?}, by date
        self.calibrations: list[dict[str, Any]] = []
        self._listeners: list[Callable[[], None]] = []

    async def async_load(self) -> None:
        """Load history from disk."""
        data = await self._store.async_load()
        self.restrings = list((data or {}).get("restrings", []))
        self.sessions = list((data or {}).get("sessions", []))
        self.calibrations = list((data or {}).get("calibrations", []))
        self._sort()

    async def async_remove(self) -> None:
        """Delete the history file (racket removed)."""
        await self._store.async_remove()

    # ------------------------------------------------------------------ queries

    @property
    def latest(self) -> dict[str, Any] | None:
        """Return the most recent restring, if any."""
        return self.restrings[-1] if self.restrings else None

    @property
    def count(self) -> int:
        """Return number of restrings."""
        return len(self.restrings)

    @property
    def total_cost(self) -> float:
        """Return the summed cost of all restrings."""
        return round(sum(r.get(ATTR_COST) or 0 for r in self.restrings), 2)

    @property
    def average_cost(self) -> float | None:
        """Return the average cost of restrings that have a cost."""
        costs = [r[ATTR_COST] for r in self.restrings if r.get(ATTR_COST) is not None]
        return round(sum(costs) / len(costs), 2) if costs else None

    def get(self, restring_id: str) -> dict[str, Any] | None:
        """Return a restring by id."""
        return next((r for r in self.restrings if r["id"] == restring_id), None)

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        """Return a play session by id."""
        return next((s for s in self.sessions if s["id"] == session_id), None)

    @property
    def play_log(self) -> tuple[tuple[date, float], ...]:
        """Logged play sessions as (date, hours), oldest first."""
        return tuple(
            (date.fromisoformat(s[ATTR_DATE]), float(s[ATTR_HOURS]))
            for s in self.sessions
        )

    def play_settings(
        self, options: Mapping[str, Any], record: dict[str, Any] | None
    ) -> PlaySettings | None:
        """Play settings for a restring, with the logged sessions up to today."""
        return play_settings(options, record, self.play_log, dt_util.now().date())

    def next_due(self, options: Mapping[str, Any]) -> Due | None:
        """When the current strings are due (logged sessions up to today)."""
        return next_due(self.latest, options, self.play_log, dt_util.now().date())

    def newest_first(self) -> list[dict[str, Any]]:
        """Return a copy of the history, most recent first (with photo URLs)."""
        return [with_image_url(self.hass, r) for r in reversed(self.restrings)]

    # ---------------------------------------------------------------- mutations

    async def async_add(self, record: dict[str, Any]) -> dict[str, Any]:
        """Add a restring and persist."""
        new = {
            "id": record.pop("id", None) or new_restring_id(),
            "created": dt_util.utcnow().isoformat(),
            **record,
        }
        self.restrings.append(new)
        await self._async_commit()
        return new

    async def async_add_many(self, records: list[dict[str, Any]]) -> int:
        """Add several restrings (an import) with one save; returns the count."""
        now = dt_util.utcnow().isoformat()
        for record in records:
            self.restrings.append(
                {"id": record.pop("id", None) or new_restring_id(), "created": now}
                | record
            )
        if records:
            await self._async_commit()
        return len(records)

    async def async_update(
        self, restring_id: str, changes: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Update fields of an existing restring and persist."""
        if (record := self.get(restring_id)) is None:
            return None
        record.update(changes)
        record["updated"] = dt_util.utcnow().isoformat()
        await self._async_commit()
        return record

    async def async_delete(self, restring_id: str) -> bool:
        """Delete a restring and persist."""
        before = len(self.restrings)
        self.restrings = [r for r in self.restrings if r["id"] != restring_id]
        if len(self.restrings) == before:
            return False
        await self._async_commit()
        return True

    async def async_add_session(self, session: dict[str, Any]) -> dict[str, Any]:
        """Log a play session (date, hours, notes) and persist."""
        new = {
            "id": new_restring_id(),
            "created": dt_util.utcnow().isoformat(),
            **session,
        }
        self.sessions.append(new)
        await self._async_commit()
        return new

    async def async_add_sessions(self, sessions: list[dict[str, Any]]) -> int:
        """Add several play sessions (an import) with one save; returns the count."""
        now = dt_util.utcnow().isoformat()
        for session in sessions:
            self.sessions.append(
                {"id": session.pop("id", None) or new_restring_id(), "created": now}
                | session
            )
        if sessions:
            await self._async_commit()
        return len(sessions)

    async def async_update_session(
        self, session_id: str, changes: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Update fields of an existing play session and persist."""
        if (session := self.get_session(session_id)) is None:
            return None
        session.update(changes)
        session["updated"] = dt_util.utcnow().isoformat()
        await self._async_commit()
        return session

    async def async_delete_session(self, session_id: str) -> dict[str, Any] | None:
        """Delete a play session and persist; returns it, or None if not found."""
        if (
            session := next((s for s in self.sessions if s["id"] == session_id), None)
        ) is None:
            return None
        self.sessions.remove(session)
        await self._async_commit()
        return session

    async def async_add_calibration(
        self, calibration: dict[str, Any]
    ) -> dict[str, Any]:
        """Store a measured tension calibration point and persist."""
        new = {
            "id": calibration.pop("id", None) or new_restring_id(),
            "created": dt_util.utcnow().isoformat(),
            **calibration,
        }
        self.calibrations.append(new)
        await self._async_commit()
        return new

    async def async_add_calibrations(self, calibrations: list[dict[str, Any]]) -> int:
        """Add several calibration measurements (backup import) with one save."""
        now = dt_util.utcnow().isoformat()
        for cal in calibrations:
            self.calibrations.append(
                {"id": cal.pop("id", None) or new_restring_id(), "created": now} | cal
            )
        if calibrations:
            await self._async_commit()
        return len(calibrations)

    async def _async_commit(self) -> None:
        self._sort()
        data: dict[str, Any] = {"restrings": self.restrings}
        if self.sessions:
            data["sessions"] = self.sessions
        if self.calibrations:
            data["calibrations"] = self.calibrations
        await self._store.async_save(data)
        for listener in list(self._listeners):
            listener()
        async_dispatcher_send(self.hass, SIGNAL_UPDATED, self.entry_id)

    def _sort(self) -> None:
        self.restrings.sort(key=lambda r: (r.get(ATTR_DATE, ""), r.get("created", "")))
        self.sessions.sort(key=lambda s: (s[ATTR_DATE], s.get("created", "")))
        self.calibrations.sort(key=lambda c: (c[ATTR_DATE], c.get("created", "")))

    # ---------------------------------------------------------------- listeners

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register a callback for history changes; returns an unsubscribe fn."""
        self._listeners.append(listener)

        @callback
        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove
