"""Turns charger state changes into OCPP transactions.

The charger runs in plug and charge mode: it starts charging on its own as
soon as a vehicle is plugged in. A transaction therefore starts at plug-in
and ends at unplug. A remote stop ends the transaction right away and keeps
the charger paused (limit 0) until the vehicle is unplugged.
"""

from __future__ import annotations

import logging
from datetime import datetime

from ocpp.v16.enums import Action, ChargePointErrorCode, ChargePointStatus, Reason

from .charger import MIN_CURRENT_MA, ChargerSnapshot
from .smart_charging import SmartCharging, parse_time
from .store import Store, Transaction

LOGGER = logging.getLogger(__name__)
CONNECTOR_ID = 1


def iso(now: datetime) -> str:
    """Format a timestamp the way OCPP expects it."""
    return now.isoformat(timespec="seconds").replace("+00:00", "Z")


class SessionTracker:
    """Owns the transaction lifecycle; writes all CP-initiated tx messages to the outbox."""

    def __init__(self, store: Store, smart: SmartCharging, default_id_tag: str) -> None:
        self._store = store
        self._smart = smart
        self._default_id_tag = default_id_tag
        self.blocked: bool = store.get("blocked", False)
        self.pending_id_tag: str | None = None
        self.last_snapshot: ChargerSnapshot | None = None

    @property
    def transaction(self) -> Transaction | None:
        return self._store.active_transaction()

    @property
    def transaction_start(self) -> datetime | None:
        tx = self.transaction
        return parse_time(tx.started_at) if tx else None

    def _set_blocked(self, blocked: bool) -> None:
        self.blocked = blocked
        self._store.set("blocked", blocked)

    def on_snapshot(self, snap: ChargerSnapshot, now: datetime, available: bool) -> None:
        """Start or stop a transaction based on the latest charger state."""
        self.last_snapshot = snap
        tx = self.transaction
        if not snap.ev_connected:
            if tx is not None:
                self.stop(Reason.ev_disconnected, now)
            if self.blocked:
                self._set_blocked(False)
            return
        if tx is None and not self.blocked and available:
            id_tag = self.pending_id_tag or self._default_id_tag
            self.pending_id_tag = None
            self.start(id_tag, snap, now)

    def start(self, id_tag: str, snap: ChargerSnapshot, now: datetime) -> None:
        timestamp = iso(now)
        local_id = self._store.open_transaction(id_tag, snap.energy_total_wh, timestamp)
        LOGGER.info("Starting transaction %s at %s Wh", local_id, snap.energy_total_wh)
        self._store.enqueue(
            Action.start_transaction,
            {
                "connector_id": CONNECTOR_ID,
                "id_tag": id_tag,
                "meter_start": snap.energy_total_wh,
                "timestamp": timestamp,
            },
            local_id,
        )

    def stop(self, reason: Reason, now: datetime) -> bool:
        tx = self.transaction
        if tx is None:
            return False
        snap = self.last_snapshot
        meter_stop = snap.energy_total_wh if snap else tx.meter_start
        LOGGER.info(
            "Stopping transaction %s (%s), %s Wh charged",
            tx.local_id,
            reason,
            meter_stop - tx.meter_start,
        )
        self._store.enqueue(
            Action.stop_transaction,
            {
                "meter_stop": meter_stop,
                "timestamp": iso(now),
                "reason": reason,
                "id_tag": tx.id_tag,
            },
            tx.local_id,
        )
        self._store.close_transaction(tx.local_id)
        self._smart.end_transaction()
        return True

    def remote_stop(self, transaction_id: int, now: datetime) -> bool:
        tx = self.transaction
        if tx is None or self._store.local_id_for(transaction_id) != tx.local_id:
            return False
        self.stop(Reason.remote, now)
        self._set_blocked(True)
        return True

    def remote_start(self, id_tag: str) -> bool:
        if self.transaction is not None:
            return False
        self.pending_id_tag = id_tag
        self._set_blocked(False)
        return True

    def deauthorize(self, now: datetime) -> None:
        """The CSMS rejected the id tag: stop and pause until unplugged."""
        if self.stop(Reason.de_authorized, now):
            self._set_blocked(True)

    def status(
        self, available: bool, limit_ma: int
    ) -> tuple[ChargePointStatus, ChargePointErrorCode, str | None]:
        """Map the charger state to an OCPP connector status."""
        snap = self.last_snapshot
        no_error = ChargePointErrorCode.no_error
        if snap is None:
            return ChargePointStatus.unavailable, no_error, None
        if snap.faulted:
            vendor_code = ",".join(str(code) for code in snap.error_codes) or snap.cp_state
            return ChargePointStatus.faulted, ChargePointErrorCode.other_error, vendor_code
        tx = self.transaction
        if not available and tx is None:
            return ChargePointStatus.unavailable, no_error, None
        if not snap.ev_connected:
            return ChargePointStatus.available, no_error, None
        if tx is None:
            if self.blocked:
                return ChargePointStatus.finishing, no_error, None
            return ChargePointStatus.preparing, no_error, None
        if snap.charging:
            return ChargePointStatus.charging, no_error, None
        # The charger applies the lowest limit of all its sources, so another
        # controller (e.g. EVCC over Modbus) can pause it while ours is open.
        if limit_ma == 0 or snap.limit_actual_ma < MIN_CURRENT_MA:
            return ChargePointStatus.suspended_evse, no_error, None
        return ChargePointStatus.suspended_ev, no_error, None
