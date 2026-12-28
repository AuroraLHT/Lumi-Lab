"""Lab faults an agent must hear about, put in front of every tool result.

A fault pld-service handles by itself still leaves the agent working on its old
picture of the chamber. On 2026-12-21 the RHEED HV dropped at 13:01:51 (a garbled
reply on the gun's link, then the watchdog switched the HV off); for ten minutes the
agent kept rotating the sample and reading a dark integrator as "beam not on the
sample", because nothing it called said otherwise. `chamber_state.rheed.last_alert`
and the `warning` event had it, but the agent had no reason to look.

MFC1 without gas is the other one. On 2026-12-23 no gas came for 18 minutes, and the
burst when it returned tripped TCG1. pld-service only warns about it (REA 5e79be6), once.

So the MCP server asks `LabAlerts` before answering any tool call, and prepends what
it returns. Cached for `TTL_S`, and never in the way: a chamber that does not answer
within `TIMEOUT_S` means no notice, not a failed call.
"""

from __future__ import annotations

import asyncio
import logging
import time

from lumi.contracts.payloads.common import Empty
from lumi.contracts.payloads.pld import PldChamberState, PldEventQuery, PldGas, PldRheed
from lumi.experiment.rheed_gun import hv_lost

log = logging.getLogger(__name__)

#: How long one look at the chamber serves the calls after it, in seconds.
TTL_S = 2.0
#: How long a look may take before the call is answered without it.
TIMEOUT_S = 2.0


def rheed_hv_notice(alert: str) -> str:
    return (
        f"LAB ALERT: RHEED HV lost ({alert}). pld-service switched the HV off itself; the "
        "beam is off, so RHEED images and integrator boxes show the dark baseline, not the "
        "sample. Discard every RHEED image and box read taken since the loss. Stop work that "
        "needs the beam and tell the person; the HV goes back on only on their word. This "
        "notice repeats on every result until the HV is back on or the gun is switched off."
    )


def mfc1_no_gas_notice(alert: str) -> str:
    return (
        f"LAB ALERT: MFC1 has no gas ({alert}). pld-service only warns: nothing was switched "
        "off, and the pressure cannot be held or reached. Do not start a deposition or a "
        "pressure wait, and do not raise the MFC1 or pressure set point: the gas can come back "
        "as a burst. If a deposition is running, tell the person at once. Ask them to check the "
        "gas supply (cylinder, regulator, hand valves). This notice repeats on every result "
        "until the flow is back or MFC1 is set to 0."
    )


class LabAlerts:
    """`notices()` -> the faults active now, as text for the agent."""

    def __init__(self, pld) -> None:
        self.pld = pld  # a client for chamber.pld: chamber_state, recent_events
        self._at = -float("inf")
        self._notices: list[str] = []
        self._lock = asyncio.Lock()

    async def notices(self) -> list[str]:
        async with self._lock:
            if time.monotonic() - self._at >= TTL_S:
                try:
                    self._notices = await asyncio.wait_for(self._look(), TIMEOUT_S)
                except Exception as exc:  # noqa: BLE001  (no chamber: no notice, not an error)
                    log.debug("lab alerts: chamber not read (%s)", exc)
                    self._notices = []
                self._at = time.monotonic()
            return list(self._notices)

    async def _look(self) -> list[str]:
        state: PldChamberState = await self.pld.call("chamber_state", Empty())
        notices = []
        if alert := await self._hv_lost(state.rheed):
            notices.append(rheed_hv_notice(alert))
        if alert := await self._mfc1_no_gas(state.gas):
            notices.append(mfc1_no_gas_notice(alert))
        return notices

    async def _mfc1_no_gas(self, gas: PldGas) -> str | None:
        """pld-service's warning, while the flow is still under half its set point (the
        service's own measure). It waits 10 s before warning, so a low flow with no warning
        is a set point that has just changed. A set point lowered to 0 ends the shortage
        without an event, hence the look at the flow first."""
        if not gas.mfc1_setpoint or gas.mfc1_flow is None or gas.mfc1_flow >= 0.5 * gas.mfc1_setpoint:
            return None
        try:
            events = (await self.pld.call("recent_events", PldEventQuery(limit=1000))).events
        except Exception as exc:  # noqa: BLE001
            log.debug("lab alerts: events not read (%s)", exc)
            return None
        for e in reversed(events):
            if "MFC1 flow follows its set point" in e.message:
                return None
            if e.kind == "warning" and "MFC1 flow is" in e.message and "check the gas supply" in e.message:
                return (f"{time.strftime('%H:%M:%S', time.localtime(e.time))} {e.message}; "
                        f"now {gas.mfc1_flow:.2f} of {gas.mfc1_setpoint:.2f} sccm")
        return None

    async def _hv_lost(self, r: PldRheed) -> str | None:
        if not r.present:
            return None
        # Switched off after the fault (rheed_all_off_gentle): the person has dealt with it.
        if not r.hv_on and not r.filament_on:
            return None
        alert = hv_lost(r)
        if r.hv_on:
            return alert
        # HV off with the filament on: `last_alert` alone does not settle it. A later alert
        # ("link quiet") overwrites it, and it still says "HV lost" after the HV was switched
        # on again and then off by hand. The latest HV-lost warning counts unless the HV went
        # on after it; `last_alert` only when the events have neither.
        try:
            events = (await self.pld.call("recent_events", PldEventQuery(limit=200))).events
        except Exception as exc:  # noqa: BLE001
            log.debug("lab alerts: events not read (%s)", exc)
            return alert
        for e in reversed(events):
            # Changes made together share a message: "RHEED filament on, to 1850 mA; HV on, to ...".
            if e.kind == "rheed" and "HV on" in e.message:
                return None
            if e.kind == "warning" and "HV lost" in e.message:
                return f"{time.strftime('%H:%M:%S', time.localtime(e.time))} {e.message}"
        return alert
