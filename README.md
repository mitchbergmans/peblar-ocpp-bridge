# Peblar OCPP bridge

Home Assistant add-on that presents a Peblar (or white-label BlueBuilt) charger to an OCPP 1.6J backoffice such as Tap Electric, for chargers whose own backoffice setting is locked. It reads and controls the charger over the local REST API.

The charger stays in plug and charge mode: it starts charging by itself on plug-in. The bridge reports that as an OCPP transaction (StartTransaction at plug-in, StopTransaction at unplug) with the charger's own MID meter readings.

## Supported OCPP 1.6J messages

| Message | How |
|---|---|
| BootNotification, Heartbeat, StatusNotification | Charger system info and CP state |
| Start/StopTransaction, MeterValues | CP state transitions, `meter` endpoint; queued in SQLite while offline |
| RemoteStopTransaction | Stops the transaction, pauses (limit 0) until unplugged |
| RemoteStartTransaction | Resumes after a remote stop, or tags the next plug-in |
| SetChargingProfile, ClearChargingProfile, GetCompositeSchedule | Profile stack evaluated by the bridge into `ChargeCurrentLimit` |
| ChangeAvailability | Limit 0 while inoperative |
| Reset (Soft/Hard), UnlockConnector | Web API (needs the charger web password) |
| Get/ChangeConfiguration, TriggerMessage, ClearCache, SendLocalList, GetLocalListVersion | Handled by the bridge |
| ReserveNow, CancelReservation, DataTransfer | Rejected |
| UpdateFirmware, GetDiagnostics | Not implemented |

## Identification

BootNotification reports the bridge as vendor (`vendor`, `model` options) and the real charger serial in `chargeBoxSerialNumber`. Keep it that way when sessions are used for ERE or reimbursement, and tell the backoffice that it is a bridge.

## Setup

1. Charger web interface: enable the local REST API with read/write access. Firmware 1.6 or later is required.
2. Tap Electric: ask support to add a generic OCPP 1.6J charger and give you the websocket URL, charge point id and password.
3. Home Assistant: add this repository under Settings > Add-ons > Add-on store > Repositories, install "Peblar OCPP bridge", fill in the options and start it.
4. Check the `Id tag status` entity after the first session. `Accepted` means Tap linked the session. `Invalid` means you need to ask Tap which id tag to send (`id_tag` option).

MQTT entities appear automatically when the Mosquitto add-on is installed. The `Max current (Home Assistant)` number caps the current on top of any OCPP charging profile. Do not let the official Peblar integration write the current limit at the same time.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r peblar_ocpp_bridge/requirements.txt pytest pytest-asyncio
.venv/bin/python -m pytest
```

The tests run the bridge against a fake charger and a mock CSMS over a real websocket.
