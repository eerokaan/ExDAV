"""Run outcome computation and read-only status diagnostics."""

from __future__ import annotations

from ..errors import CalDAVError, ConfigError, ExchangeError, TransientError
from ..models import JobBinding, RunStatus
from .common import RunOutcome, RunnerContext


class StatusMixin(RunnerContext):
    def _final_status(self, outcome: RunOutcome) -> RunStatus:
        """Success requires that every read completed and no work is left."""
        if outcome.blocked:
            return RunStatus.BLOCKED
        if (
            not outcome.source_complete
            or not outcome.render_complete
            or not outcome.inventory_complete
        ):
            return RunStatus.INCOMPLETE
        if outcome.pending or outcome.counters.failed:
            return RunStatus.INCOMPLETE
        return RunStatus.SUCCESS

    def _dry_run_status(self, outcome: RunOutcome) -> RunStatus:
        if outcome.blocked:
            return RunStatus.BLOCKED
        if (
            not outcome.source_complete
            or not outcome.render_complete
            or not outcome.inventory_complete
        ):
            return RunStatus.INCOMPLETE
        return RunStatus.PLANNED

    def check_connectivity(self) -> dict[str, str]:
        """Live read-only checks used by ``status``. Writes nothing."""
        report: dict[str, str] = {}
        exchange_ok = False
        exchange_temporarily_unavailable = False
        try:
            self._reader.connect()
            report["exchange"] = f"ok ({self._reader.exchange_version})"
            report["exchange_folder"] = "resolved"
            exchange_ok = True
        except TransientError as exc:
            report["exchange"] = f"temporarily unavailable: {exc}"
            exchange_temporarily_unavailable = True
        except (ConfigError, ExchangeError) as exc:
            # The CLI redactor scrubs these operational messages before output.
            report["exchange"] = f"failed: {exc}"

        try:
            self._adapter.connect()
            href = self._adapter.discover()
            report["caldav"] = f"ok ({self._profile.describe()})"
            report["caldav_discovery"] = "ok"
            report["caldav_collection"] = href
        except TransientError as exc:
            report["caldav"] = f"temporarily unavailable: {exc}"
            report["caldav_discovery"] = f"temporarily unavailable: {exc}"
            return report
        except (ConfigError, CalDAVError) as exc:
            report["caldav"] = f"failed: {exc}"
            report["caldav_discovery"] = f"failed: {exc}"
            return report

        try:
            report["caldav_vevent"] = (
                "supported" if self._adapter.check_supports_vevent() else "NOT advertised"
            )
        except TransientError as exc:
            report["caldav_vevent"] = f"temporarily unavailable: {exc}"
        except (ConfigError, CalDAVError) as exc:
            report["caldav_vevent"] = f"failed: {exc}"

        try:
            # The adapter's request timeout remains the status command's 15
            # seconds, while the object cap prevents diagnostics from walking
            # an arbitrarily large collection one GET at a time.
            inventory = self._adapter.inventory(max_resources=100)
            report["caldav_inventory"] = (
                "complete"
                if inventory.complete
                else "incomplete: bounded read could not account for every resource"
            )
        except TransientError as exc:
            report["caldav_inventory"] = f"temporarily unavailable: {exc}"
        except (ConfigError, CalDAVError) as exc:
            report["caldav_inventory"] = f"failed: {exc}"

        binding = self._store.get_binding()
        if binding is None:
            report["binding"] = "none (fresh/uninitialized state; status is read-only)"
        elif exchange_temporarily_unavailable:
            report["binding"] = "temporarily unavailable: Exchange binding cannot be verified"
        elif not exchange_ok:
            # The folder ID cannot be resolved without Exchange, so the binding
            # is unverified rather than known-good.
            report["binding"] = "NOT verified: Exchange is unreachable"
        else:
            drift = binding.mismatches(
                JobBinding(
                    exchange_server=self._config.exchange.server.lower(),
                    exchange_account=self._config.exchange.account.lower(),
                    exchange_folder_id=self._reader.folder_id,
                    caldav_type=self._config.caldav.type,
                    caldav_origin=self._adapter.origin,
                    caldav_href=self._adapter.calendar_href,
                )
            )
            report["binding"] = "ok" if not drift else "MISMATCH: " + ", ".join(drift)
        return report
