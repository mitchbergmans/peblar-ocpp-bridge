"""OCPP 1.6 smart charging profiles evaluated locally into one current limit.

The charger has no notion of charging profiles, only a charge current limit,
so the bridge keeps the profile stack itself and resolves it to amps.
Profiles arrive in snake_case because the ocpp library converts payloads.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from ocpp.v16.enums import (
    ChargingProfileKindType,
    ChargingProfilePurposeType,
    ChargingProfileStatus,
    ChargingRateUnitType,
    RecurrencyKind,
)

from .store import Store

MAX_STACK_LEVEL = 10
MAX_PROFILES = 10
NOMINAL_VOLTAGE = 230.0
STORE_KEY = "charging_profiles"


def parse_time(value: str) -> datetime:
    """Parse an OCPP timestamp into an aware datetime."""
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class SmartCharging:
    """Keeps the charging profile stack and resolves it to a limit in amps."""

    def __init__(self, store: Store, phase_count: int) -> None:
        self._store = store
        self._phase_count = phase_count
        self.profiles: list[dict[str, Any]] = store.get(STORE_KEY, [])

    def _save(self) -> None:
        self._store.set(STORE_KEY, self.profiles)

    def set_profile(
        self,
        connector_id: int,
        profile: dict[str, Any],
        active_transaction_id: int | None,
    ) -> ChargingProfileStatus:
        purpose = profile["charging_profile_purpose"]
        if profile["stack_level"] > MAX_STACK_LEVEL:
            return ChargingProfileStatus.rejected
        if purpose == ChargingProfilePurposeType.tx_profile:
            if connector_id == 0 or active_transaction_id is None:
                return ChargingProfileStatus.rejected
            requested = profile.get("transaction_id")
            if requested is not None and requested != active_transaction_id:
                return ChargingProfileStatus.rejected
            profile = {**profile, "transaction_id": active_transaction_id}
        if (
            purpose == ChargingProfilePurposeType.charge_point_max_profile
            and connector_id != 0
        ):
            return ChargingProfileStatus.rejected
        kind = profile["charging_profile_kind"]
        schedule = profile["charging_schedule"]
        if kind != ChargingProfileKindType.relative and not schedule.get("start_schedule"):
            return ChargingProfileStatus.rejected

        # Same id, or same purpose and stack level, replaces the existing one.
        self.profiles = [
            p
            for p in self.profiles
            if p["charging_profile_id"] != profile["charging_profile_id"]
            and not (
                p["charging_profile_purpose"] == purpose
                and p["stack_level"] == profile["stack_level"]
            )
        ]
        if len(self.profiles) >= MAX_PROFILES:
            return ChargingProfileStatus.rejected
        self.profiles.append(profile)
        self._save()
        return ChargingProfileStatus.accepted

    def clear(
        self,
        profile_id: int | None = None,
        purpose: str | None = None,
        stack_level: int | None = None,
    ) -> bool:
        def matches(p: dict[str, Any]) -> bool:
            if profile_id is not None:
                return p["charging_profile_id"] == profile_id
            if purpose is not None and p["charging_profile_purpose"] != purpose:
                return False
            return stack_level is None or p["stack_level"] == stack_level

        kept = [p for p in self.profiles if not matches(p)]
        removed = len(kept) != len(self.profiles)
        self.profiles = kept
        self._save()
        return removed

    def end_transaction(self) -> None:
        """TxProfiles only live as long as their transaction."""
        self.clear(purpose=ChargingProfilePurposeType.tx_profile)

    def _to_amps(self, limit: float, unit: str, phases: int | None) -> float:
        if unit == ChargingRateUnitType.watts:
            return limit / (NOMINAL_VOLTAGE * (phases or self._phase_count))
        return limit

    def _schedule_start(
        self, profile: dict[str, Any], now: datetime, tx_start: datetime | None
    ) -> datetime | None:
        schedule = profile["charging_schedule"]
        kind = profile["charging_profile_kind"]
        if kind == ChargingProfileKindType.relative:
            return tx_start or now
        start = parse_time(schedule["start_schedule"])
        if kind == ChargingProfileKindType.recurring:
            period = (
                timedelta(weeks=1)
                if profile.get("recurrency_kind") == RecurrencyKind.weekly
                else timedelta(days=1)
            )
            if start <= now:
                start += ((now - start) // period) * period
        return start

    def _profile_limit(
        self, profile: dict[str, Any], now: datetime, tx_start: datetime | None
    ) -> float | None:
        if profile.get("valid_from") and parse_time(profile["valid_from"]) > now:
            return None
        if profile.get("valid_to") and parse_time(profile["valid_to"]) <= now:
            return None
        start = self._schedule_start(profile, now, tx_start)
        if start is None or start > now:
            return None
        schedule = profile["charging_schedule"]
        offset = (now - start).total_seconds()
        if schedule.get("duration") is not None and offset >= schedule["duration"]:
            return None
        current: dict[str, Any] | None = None
        for period in sorted(
            schedule["charging_schedule_period"], key=lambda p: p["start_period"]
        ):
            if period["start_period"] <= offset:
                current = period
        if current is None:
            return None
        return self._to_amps(
            current["limit"], schedule["charging_rate_unit"], current.get("number_phases")
        )

    def _purpose_limit(
        self, purpose: str, now: datetime, tx_start: datetime | None
    ) -> float | None:
        candidates = sorted(
            (p for p in self.profiles if p["charging_profile_purpose"] == purpose),
            key=lambda p: p["stack_level"],
            reverse=True,
        )
        for profile in candidates:
            limit = self._profile_limit(profile, now, tx_start)
            if limit is not None:
                return limit
        return None

    def limit_at(self, now: datetime, tx_start: datetime | None) -> float | None:
        """Return the limit in amps at `now`, or None when no profile applies."""
        limits = [
            self._purpose_limit(ChargingProfilePurposeType.charge_point_max_profile, now, tx_start)
        ]
        tx_limit = None
        if tx_start is not None:
            tx_limit = self._purpose_limit(ChargingProfilePurposeType.tx_profile, now, tx_start)
        if tx_limit is None:
            tx_limit = self._purpose_limit(
                ChargingProfilePurposeType.tx_default_profile, now, tx_start
            )
        limits.append(tx_limit)
        known = [limit for limit in limits if limit is not None]
        return min(known) if known else None

    def composite_schedule(
        self,
        now: datetime,
        duration: int,
        unit: str | None,
        tx_start: datetime | None,
        max_current_a: float,
        step_s: int = 60,
    ) -> dict[str, Any]:
        """Sample the stack over `duration` seconds into a single schedule."""
        periods: list[dict[str, Any]] = []
        for offset in range(0, max(duration, 1), step_s):
            limit = self.limit_at(now + timedelta(seconds=offset), tx_start)
            amps = min(limit, max_current_a) if limit is not None else max_current_a
            value = (
                round(amps * NOMINAL_VOLTAGE * self._phase_count, 1)
                if unit == ChargingRateUnitType.watts
                else round(amps, 1)
            )
            if not periods or periods[-1]["limit"] != value:
                periods.append({"start_period": offset, "limit": value})
        return {
            "duration": duration,
            "start_schedule": now.isoformat().replace("+00:00", "Z"),
            "charging_rate_unit": unit or ChargingRateUnitType.amps,
            "charging_schedule_period": periods,
        }
