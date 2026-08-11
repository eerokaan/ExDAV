"""Command line interface.

Every command that opens the database takes the process lock, because every
such command applies log retention and therefore writes. Exit codes are
categorised so that a scheduler can distinguish "another run is already going"
from "this data will never converge without intervention".
"""

from __future__ import annotations

import argparse
import enum
import sys
from collections.abc import Callable

from . import __version__
from .config import Config
from .config import load as load_config
from .errors import (
    BindingError,
    BlockedError,
    CalDAVError,
    ConfigError,
    ExchangeError,
    ExitCode,
    LockContentionError,
    LockError,
    PreconditionFailedError,
    StateError,
    TransientError,
)
from .lock import ProcessLock
from .logging import (
    apply_retention,
    attach_database_logging,
    bootstrap_stderr_logging,
    format_log_row,
    get_logger,
    set_stderr_level,
)
from .models import RunMode, RunStatus
from .state import StateStore, from_iso_datetime
from .sync import Runner

log = get_logger("cli")

_ARGV_CONTROL_PLACEHOLDER = "[invalid-control-argument]"


class _FailureKind(enum.Enum):
    LOCKED = "locked"
    LOCK = "lock"
    CONFIG = "config"
    STATE = "state"
    BLOCKED = "blocked"
    INCOMPLETE = "incomplete"
    PERMANENT = "permanent"
    INTERNAL = "internal"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m exdav",
        description=(
            "Copy events one way from Microsoft Exchange to CalDAV."
        ),
    )
    parser.add_argument("--version", action="version", version=f"ExDAV {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    sync = subparsers.add_parser("sync", help="run one synchronization cycle")
    sync.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "discover, read, render and plan without writing CalDAV or committing "
            "synchronization state"
        ),
    )

    subparsers.add_parser(
        "init",
        help="discover both endpoints and deliberately bind this database to them",
    )
    subparsers.add_parser("status", help="report configuration, state and live connectivity")
    subparsers.add_parser("log", help="print retained operational logs")
    subparsers.add_parser(
        "retry-exhausted",
        help="reopen operations blocked after exhausting their retry limit",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    runner_factory: Callable[..., Runner] = Runner,
) -> int:
    parser = build_parser()
    raw_argv = sys.argv[1:] if argv is None else argv
    # argparse writes invalid arguments directly to stderr. Check them before
    # parsing so an attacker-controlled control sequence is never echoed. A
    # control-bearing argument is replaced wholesale rather than normalized
    # into a potentially valid command.
    safe_argv = [
        _ARGV_CONTROL_PLACEHOLDER
        if _contains_terminal_control(argument)
        else argument
        for argument in raw_argv
    ]
    try:
        args = parser.parse_args(safe_argv)
    except SystemExit as exc:
        # --help and --version exit zero. Usage errors are broken input, not a
        # retryable runtime failure.
        if exc.code in (None, 0):
            return int(ExitCode.SUCCESS)
        return int(ExitCode.BROKEN)

    logger = bootstrap_stderr_logging()

    try:
        config = load_config()
    except ConfigError as exc:
        return _report_top_level_failure(exc)

    for warning in config.warnings:
        detail = _one_line(warning)
        print(f"exdav: WARNING: {detail[:1].upper() + detail[1:]}", file=sys.stderr)

    set_stderr_level(logger, config.misc.loglevel)

    try:
        return _dispatch(args, config, logger, runner_factory)
    except KeyboardInterrupt:
        print("exdav: interrupted", file=sys.stderr)
        return int(ExitCode.INCOMPLETE)
    except Exception as exc:  # noqa: BLE001 - the CLI must never emit a raw traceback
        return _report_top_level_failure(exc)


def _dispatch(
    args,
    config: Config,
    logger,
    runner_factory: Callable[..., Runner],
) -> int:
    lock = ProcessLock(config.lock_path)
    lock.acquire()
    store = StateStore(config.misc.database)
    handler = None
    try:
        store.open()

        # Retention runs before the first persisted log row of the command and
        # again at exit, so an operator who lowers the retention window sees it
        # take effect immediately.
        apply_retention(store, config.misc.logretention)

        handler = attach_database_logging(logger, store, level=config.misc.loglevel)
        for warning in config.warnings:
            handler.persist_warning(warning)

        try:
            if args.command == "init":
                return _cmd_init(config, store, runner_factory)
            if args.command == "sync":
                return _cmd_sync(
                    config,
                    store,
                    handler,
                    dry_run=args.dry_run,
                    runner_factory=runner_factory,
                )
            if args.command == "status":
                return _cmd_status(config, store, runner_factory)
            if args.command == "log":
                return _cmd_log(store)
            if args.command == "retry-exhausted":
                return _cmd_retry_exhausted(store)
            print(f"exdav: unknown command {args.command!r}", file=sys.stderr)
            return int(ExitCode.CONFIG)
        except Exception as exc:  # noqa: BLE001 - command failures become process outcomes
            return _report_command_failure(config, args.command, exc)
    finally:
        try:
            if handler is not None:
                try:
                    handler.flush()
                finally:
                    logger.removeHandler(handler)
                    apply_retention(store, config.misc.logretention)
                    handler.close()
            store.close()
        finally:
            lock.release()


def _cmd_sync(
    config: Config,
    store: StateStore,
    handler,
    *,
    dry_run: bool,
    runner_factory: Callable[..., Runner],
) -> int:
    if store.get_binding() is None:
        raise BindingError(
            "this database is not initialized; run 'python -m exdav init' deliberately "
            "before sync"
        )
    runner = runner_factory(config, store, dry_run=dry_run)
    mode = RunMode.DRY_RUN if dry_run else RunMode.SYNC
    try:
        with store.transaction():
            run_id = store.begin_run(mode)
    except BaseException:
        runner.close()
        raise
    handler.run_id = run_id

    try:
        try:
            outcome = runner.run(run_id)
        finally:
            runner.close()
    except StateError:
        # The failing storage layer is not asked to record its own failure.
        raise
    except KeyboardInterrupt:
        _try_finalize_failed_run(store, run_id, runner, RunStatus.INCOMPLETE)
        raise
    except (BindingError, ConfigError):
        _try_finalize_failed_run(store, run_id, runner, RunStatus.FAILED)
        raise
    except Exception as exc:  # noqa: BLE001 - sync failures become durable run outcomes
        kind = _failure_kind(exc)
        status = RunStatus.BLOCKED if kind is _FailureKind.BLOCKED else RunStatus.FAILED
        _try_finalize_failed_run(store, run_id, runner, status)
        return _report_sync_failure(config, exc, kind)

    with store.transaction():
        store.finalize_run(
            run_id,
            status=outcome.status,
            counters=outcome.counters,
        )

    _print_summary(outcome, dry_run=dry_run)
    if outcome.notes:
        print(
            f"exdav: {len(outcome.notes)} additional run notes omitted from terminal output",
            file=sys.stderr,
        )

    if outcome.status in (RunStatus.SUCCESS, RunStatus.PLANNED):
        return int(ExitCode.SUCCESS)
    if outcome.status is RunStatus.BLOCKED:
        return int(ExitCode.BLOCKED)
    return int(ExitCode.INCOMPLETE)


def _cmd_init(
    config: Config,
    store: StateStore,
    runner_factory: Callable[..., Runner],
) -> int:
    """Read-only endpoint discovery followed by deliberate local binding."""
    runner = runner_factory(config, store)
    try:
        _, created = runner.initialize()
    finally:
        runner.close()
    action = "initialized" if created else "already initialized"
    print(f"exdav: {action} job binding", file=sys.stderr)
    return int(ExitCode.SUCCESS)


def _try_finalize_failed_run(
    store: StateStore,
    run_id: str,
    runner: Runner,
    status: RunStatus,
) -> None:
    """Record failure when possible without recursing into failed storage."""
    try:
        with store.transaction():
            store.finalize_run(
                run_id,
                status=status,
                counters=runner._counters,
            )
    except StateError as exc:
        log.error("could not persist failed-run bookkeeping", exc_info=exc)


def _print_summary(outcome, *, dry_run: bool) -> None:
    counters = outcome.counters
    prefix = "would " if dry_run else ""
    print(
        f"exdav: {outcome.status}: "
        f"{counters.source_items} source events, "
        f"{prefix}create {counters.creates}, {prefix}update {counters.updates}, "
        f"{prefix}delete {counters.deletes}",
        file=sys.stderr,
    )
    if counters.blocked:
        print(f"exdav: {counters.blocked} events are blocked", file=sys.stderr)
    if outcome.pending:
        pending_text = (
            "operations would be queued by this plan"
            if dry_run
            else "operations remain pending"
        )
        print(f"exdav: {outcome.pending} {pending_text}", file=sys.stderr)


def _cmd_status(
    config: Config,
    store: StateStore,
    runner_factory: Callable[..., Runner],
) -> int:
    problems = store.integrity_check()
    binding = store.get_binding()
    counts = store.counts()
    last_run = store.last_run()

    print(f"ExDAV {__version__}")
    config_location = _one_line(str(config.base_dir / "config.toml"))
    database_location = _one_line(str(config.misc.database))
    print(f"config:        {config_location}")
    print(f"database:      {database_location}")
    print(f"profile:       {config.caldav.type}")
    print(f"timezone:      {config.exchange.timezone}")
    print(f"log retention: {config.misc.logretention or 'indefinite'}")
    print()

    print("database integrity: " + ("ok" if not problems else "PROBLEMS"))
    for problem in problems:
        print(f"  - {_one_line(problem)}")

    if binding is None:
        print("*** WARNING: THIS DATABASE HAS NO PRODUCTION STATE BINDING ***")
        print("binding:       none (fresh/uninitialized state)")
        print(
            "WARNING: if an earlier production database was lost, syncing can create duplicate "
            "copies of old ExDAV events. Restore the production database before syncing."
        )
    else:
        print("binding:       initialized")
        print(f"  target origin: {_one_line(binding.caldav_origin)}")
        print(f"  collection:    {_one_line(binding.caldav_href)}")

    last_success = store.get_last_success()
    print(f"last success:  {last_success.isoformat() if last_success else 'never'}")
    if last_run:
        started = from_iso_datetime(last_run["started_at"])
        ended = from_iso_datetime(last_run["ended_at"])
        state = last_run["status"]
        if ended is None and state == str(RunStatus.RUNNING):
            state = "interrupted"
        last_run_line = (
            f"last run:      {state} ({last_run['mode']}) "
            f"started {started.isoformat() if started else '?'}"
        )
        print(_one_line(last_run_line))
        if last_run["counters"]:
            print(f"  counters:    {_one_line(last_run['counters'])}")

    print()
    for key in sorted(counts):
        print(f"{key + ':':<22}{counts[key]}")

    blocked = store.blocked_events()
    if blocked:
        print()
        print(f"blocked events ({len(blocked)}):")
        for event in blocked[:20]:
            reason = _one_line(event.render_error or "unknown reason")
            print(f"  {_one_line(event.event_uuid)}  {reason}")
        if len(blocked) > 20:
            print(f"  ... and {len(blocked) - 20} more")

    print()
    print("live checks:")
    # Fail fast and with a short timeout: status is a diagnostic, so an
    # unreachable server should be reported, not waited on.
    runner = runner_factory(config, store, fail_fast=True, timeout_seconds=15)
    try:
        report = runner.check_connectivity()
    finally:
        runner.close()
    for key in (
        "exchange",
        "exchange_folder",
        "caldav",
        "caldav_discovery",
        "caldav_collection",
        "caldav_vevent",
        "caldav_inventory",
        "binding",
    ):
        if key in report:
            print(f"  {key + ':':<20}{_one_line(report[key])}")

    failed = any(
        str(value).startswith(("failed", "MISMATCH", "NOT", "unreadable"))
        for value in report.values()
    )
    last_run_status = str(last_run["status"]) if last_run else None
    last_run_ended = from_iso_datetime(last_run["ended_at"]) if last_run else None
    permanent_failed_run = last_run_status == str(RunStatus.FAILED)
    blocked_state = bool(
        blocked
        or counts.get("blocked_events", 0)
        or counts.get("blocked_operations", 0)
        or last_run_status == str(RunStatus.BLOCKED)
    )
    incomplete_state = bool(
        counts.get("pending_operations", 0)
        or last_run_status == str(RunStatus.INCOMPLETE)
        or last_run_status == str(RunStatus.RUNNING)
        or (last_run is not None and last_run_ended is None)
    )

    # Binding loss and permanent failures take precedence over operational
    # backlog. A newly bound deployment may legitimately have no runs and
    # no historical success, so that display value is deliberately not a gate.
    if problems or failed or binding is None or permanent_failed_run:
        return int(ExitCode.CONFIG)
    if blocked_state:
        return int(ExitCode.BLOCKED)
    incomplete = any(
        str(value).startswith(("temporarily unavailable", "incomplete:"))
        for value in report.values()
    )
    if incomplete or incomplete_state:
        return int(ExitCode.INCOMPLETE)
    return int(ExitCode.SUCCESS)


def _cmd_log(store: StateStore) -> int:
    for row in store.iter_logs():
        print(format_log_row(row))
    return int(ExitCode.SUCCESS)


def _cmd_retry_exhausted(store: StateStore) -> int:
    with store.transaction():
        reopened = store.reopen_retry_exhausted_operations()
    print(f"exdav: reopened {reopened} retry-exhausted operation(s)")
    return int(ExitCode.SUCCESS)


def _one_line(value: str) -> str:
    return value.replace("\r", " ").replace("\n", " ")


def _contains_terminal_control(value: str) -> bool:
    for character in value:
        codepoint = ord(character)
        if (
            codepoint <= 0x1F
            or 0x7F <= codepoint <= 0x9F
            or 0x202A <= codepoint <= 0x202E
            or codepoint in (0x2028, 0x2029)
            or 0x2066 <= codepoint <= 0x2069
        ):
            return True
    return False


def _failure_kind(exc: BaseException) -> _FailureKind:
    if isinstance(exc, LockContentionError):
        return _FailureKind.LOCKED
    if isinstance(exc, LockError):
        return _FailureKind.LOCK
    if isinstance(exc, ConfigError):
        return _FailureKind.CONFIG
    if isinstance(exc, StateError):
        return _FailureKind.STATE
    if isinstance(exc, BlockedError):
        return _FailureKind.BLOCKED
    if isinstance(exc, (TransientError, PreconditionFailedError)):
        return _FailureKind.INCOMPLETE
    if isinstance(exc, (CalDAVError, ExchangeError)):
        return _FailureKind.PERMANENT
    return _FailureKind.INTERNAL


def _report_top_level_failure(exc: BaseException) -> int:
    kind = _failure_kind(exc)
    reports = {
        _FailureKind.LOCKED: ("lock contention", ExitCode.LOCKED),
        _FailureKind.LOCK: ("unsafe or unusable lock", ExitCode.CONFIG),
        _FailureKind.CONFIG: ("configuration error", ExitCode.CONFIG),
        _FailureKind.STATE: ("state error", ExitCode.CONFIG),
        _FailureKind.BLOCKED: ("blocked", ExitCode.BLOCKED),
        _FailureKind.INCOMPLETE: ("command incomplete", ExitCode.INCOMPLETE),
        _FailureKind.PERMANENT: (
            "configuration or permanent server error",
            ExitCode.CONFIG,
        ),
        _FailureKind.INTERNAL: ("internal error", ExitCode.INTERNAL),
    }
    label, code = reports[kind]
    _print_diagnostic(label, exc, include_type=kind is _FailureKind.INTERNAL)
    return int(code)


def _report_command_failure(config: Config, command: str, exc: Exception) -> int:
    kind = _failure_kind(exc)
    if kind is _FailureKind.BLOCKED:
        log.error(f"{command} command blocked", exc_info=exc)
        _print_if_error_filtered(config, f"{command} blocked", exc)
        return int(ExitCode.BLOCKED)
    if kind in (_FailureKind.CONFIG, _FailureKind.STATE):
        log.error(f"{command} command failed", exc_info=exc)
        _print_if_error_filtered(config, f"{command} failed", exc)
        return int(ExitCode.CONFIG)
    if kind is _FailureKind.INCOMPLETE:
        log.error(f"{command} command did not complete", exc_info=exc)
        _print_if_error_filtered(config, f"{command} did not complete", exc)
        return int(ExitCode.INCOMPLETE)
    if kind is _FailureKind.PERMANENT:
        log.error(f"{command} command failed permanently", exc_info=exc)
        _print_if_error_filtered(config, f"{command} configuration or server failure", exc)
        return int(ExitCode.CONFIG)

    # Internal defects are CRITICAL so the database row survives even with
    # loglevel = CRITICAL.
    log.critical(f"internal error during {command}", exc_info=exc)
    return int(ExitCode.INTERNAL)


def _report_sync_failure(
    config: Config,
    exc: Exception,
    kind: _FailureKind,
) -> int:
    if kind is _FailureKind.BLOCKED:
        log.error("synchronization is blocked", exc_info=exc)
        _print_if_error_filtered(config, "synchronization blocked", exc)
        return int(ExitCode.BLOCKED)
    if kind is _FailureKind.INCOMPLETE:
        log.error("synchronization did not complete", exc_info=exc)
        _print_if_error_filtered(config, "synchronization did not complete", exc)
        return int(ExitCode.INCOMPLETE)
    if kind is _FailureKind.PERMANENT:
        log.error("synchronization failed permanently", exc_info=exc)
        _print_if_error_filtered(
            config,
            "synchronization configuration or server failure",
            exc,
        )
        return int(ExitCode.CONFIG)

    log.critical("internal error during synchronization", exc_info=exc)
    return int(ExitCode.INTERNAL)


def _print_diagnostic(
    label: str,
    exc: BaseException,
    *,
    include_type: bool = False,
) -> None:
    detail = _one_line(str(exc)).strip()
    type_prefix = f"{type(exc).__name__}: " if include_type else ""
    suffix = f": {type_prefix}{detail}" if detail else f": {type(exc).__name__}"
    print(f"exdav: {label}{suffix}", file=sys.stderr)


def _print_if_error_filtered(
    config: Config, label: str, exc: BaseException
) -> None:
    if config.misc.loglevel == "CRITICAL":
        _print_diagnostic(label, exc)
