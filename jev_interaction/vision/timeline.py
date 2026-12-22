"""Runtime text-only camera observation timeline scoped to one live camera epoch.

Design:
- Retains at most 60 s and 12 text observations (no images are ever stored).
- Tracks `played` (at least one reply carrying this observation started playback) and `revision`
  (scene change counter at sample time).
- Clears completely when the camera turns off, stalls, changes epoch, or the call ends.
- Verifies exact scene continuity before reusing a fresh (<4 s) observation for an `inspect` request.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class CameraEvent:
    """One text observation recorded on the call clock."""

    at: float
    observation: str
    use: str
    played: bool = False
    gen: int = 0
    revision: int = 0


class CameraTimeline:
    """Bounded 60 s / 12-item text observation history for one live camera session."""

    def __init__(self, *, max_age_s: float = 60.0, max_items: int = 12, reuse_s: float = 4.0):
        self.max_age_s = max_age_s
        self.max_items = max_items
        self.reuse_s = reuse_s
        self.events: list[CameraEvent] = []

    def clear(self) -> None:
        self.events.clear()

    def prune(self, now: float) -> None:
        while self.events and (now - self.events[0].at >= self.max_age_s or len(self.events) > self.max_items):
            self.events.pop(0)

    def remember(self, at: float, observation: str, use: str, *, gen: int = 0, revision: int = 0, now: float | None = None) -> CameraEvent:
        ev = CameraEvent(at=round(at, 3), observation=observation[:320], use=use, gen=gen, revision=revision)
        self.events.append(ev)
        self.prune(at if now is None else now)
        return ev

    def attach_gen(self, observation: str, gen: int) -> None:
        """Associate the newest unattached matching observation with the reply generation that received it."""
        for item in reversed(self.events):
            if item.observation == observation and item.gen == 0:
                item.gen = gen
                return

    def mark_played(self, gen: int) -> None:
        """Mark observations carried by `gen` as played once playback is confirmed."""
        if gen <= 0:
            return
        for item in self.events:
            if item.gen == gen:
                item.played = True

    def recent(self, now: float, ledger_turns: list | None = None) -> list[dict]:
        """Build the unified <=60 s timeline of camera observations and user utterances, oldest first."""
        self.prune(now)
        items: list[dict] = []
        for ev in self.events[-self.max_items:]:
            age = now - ev.at
            if 0 <= age < self.max_age_s:
                items.append({
                    "ago_s": round(age, 1),
                    "observation": ev.observation[:320],
                    "played": bool(ev.played),
                    "use": ev.use,
                })
        if not items:
            return []
        for turn in (ledger_turns or [])[-24:]:
            if getattr(turn, "role", None) != "user" or not getattr(turn, "text", None) or getattr(turn, "at", None) is None:
                continue
            age = now - float(turn.at)
            if 0 <= age < self.max_age_s:
                items.append({"ago_s": round(age, 1), "user": str(turn.text)[:160]})
        return sorted(items, key=lambda item: -item["ago_s"])

    def fresh_candidate(self, now: float) -> dict | None:
        """Only the latest observation can be a reuse candidate when <4 s old and not ignored."""
        self.prune(now)
        if not self.events:
            return None
        latest = self.events[-1]
        age = now - latest.at
        if 0 <= age < self.reuse_s and latest.use != "ignore":
            return {
                "ago_s": round(age, 1),
                "observation": latest.observation[:320],
                "played": bool(latest.played),
                "use": latest.use,
            }
        return None

    def earlier_for_relate(self, now: float, limit: int = 5) -> list[dict]:
        """Up to 5 recent non-ignored observations for `relate` turns."""
        self.prune(now)
        out = [
            {
                "ago_s": round(max(0.0, now - ev.at), 1),
                "observation": ev.observation[:320],
                "played": bool(ev.played),
                "use": ev.use,
            }
            for ev in self.events
            if ev.use != "ignore" and 0 <= now - ev.at < self.max_age_s
        ]
        return out[-limit:]

    def is_duplicate_played(self, observation: str) -> bool:
        """True if an identical observation was already delivered in a played reply."""
        norm = observation.strip().casefold()
        return any(ev.played and ev.observation.strip().casefold() == norm for ev in self.events)

    def reusable(
        self,
        now: float,
        *,
        epoch: int,
        active_epoch: int,
        latest_revision: int,
        reuse_at: float,
    ) -> CameraEvent | None:
        """Commit-time continuity recheck: same epoch, same event timestamp, same scene revision, <4 s old."""
        if not self.events or epoch == 0 or epoch != active_epoch:
            return None
        last = self.events[-1]
        if (
            latest_revision != last.revision
            or last.at != reuse_at
            or last.use == "ignore"
            or now - last.at >= self.reuse_s
        ):
            return None
        return last
