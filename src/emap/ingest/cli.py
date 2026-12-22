"""Command-line interface for ``emap``.

Exit codes:
- 0: everything succeeded
- 1: check/verify found issues, or a Telegram/runtime error happened
- 2: bad config or CLI usage
- 3: another process already holds the session lock
- 4: we lost the session lock while running
"""

import argparse
import asyncio
import contextlib
import io
import json
import signal
import sys
import urllib.error
import urllib.request
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from emap.core.cli import EXIT_CONFIG as EXIT_CONFIG
from emap.core.cli import EXIT_OK as EXIT_OK
from emap.core.cli import EXIT_PROBLEMS as EXIT_PROBLEMS
from emap.core.cli import load_or_report
from emap.core.settings import (
    SessionRole,
    Settings,
    TelegramSettings,
    get_settings,
    get_telegram_settings,
)
from emap.db.models import Origin
from emap.db.session import asyncpg_dsn, make_engine
from emap.ingest.backfill import Backfiller
from emap.ingest.check import parse_when, run_check, run_verify
from emap.ingest.export import UnknownSourcesError, export
from emap.ingest.jsonl import FileFormatError
from emap.ingest.listener import Listener, StopReason
from emap.ingest.lock import (
    EXIT_LOCK_HELD,
    EXIT_LOCK_LOST,
    LockHeldError,
    LockLostError,
    SingletonLock,
    run_locked,
)
from emap.ingest.registry import SourceRegistry
from emap.ingest.replay import WrongDatabaseError, refuse_mixed
from emap.ingest.replay import prepare as prepare_replay
from emap.ingest.repository import RawMessageRepository
from emap.ingest.sources.telegram import (
    NotLoggedInError,
    SessionInvalidError,
    TelegramRateLimitedError,
    TelegramSource,
    login,
    open_directory,
)
from emap.ingest.sources_sync import SyncError, load_sources_file, sync_sources
from emap.ingest.writer import Writer
from emap.observability import metrics
from emap.observability.health import DbProbe, Health, serve
from emap.observability.logs import configure_logging
from emap.observability.settings import ObservabilitySettings
from emap.observability.telemetry import setup_telemetry
from emap.worker.cli import add_worker_subparser, dispatch_worker

DEFAULT_SOURCES_FILE = Path("config/sources.yaml")
_CONFIG_HEADING = "configuration (.env / environment)"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="emap", description="Emergency map: tg-listener tools")
    commands = parser.add_subparsers(dest="command", required=True)

    sources = commands.add_parser("sources", help="manage the channel list")
    sources_cmd = sources.add_subparsers(dest="sources_command", required=True)
    sync = sources_cmd.add_parser("sync", help="sync config/sources.yaml into the DB")
    sync.add_argument("--file", type=Path, default=DEFAULT_SOURCES_FILE)
    sync.add_argument("--dry-run", action="store_true", help="print the plan, write nothing")

    login_p = commands.add_parser("login", help="log a Telegram session in (interactive)")
    login_p.add_argument(
        "--session",
        type=SessionRole,
        choices=list(SessionRole),
        default=SessionRole.LISTENER,
        help="which session file to log in (default: listener)",
    )

    check = commands.add_parser(
        "check", help="resolve sources against Telegram, fill peer ids, verify history"
    )
    check.add_argument("--dry-run", action="store_true", help="report only, write no peer ids")
    check.add_argument(
        "--verify-since",
        metavar="WHEN",
        help="also diff channel history against raw_messages from WHEN (30m, 2h, 1d or ISO 8601)",
    )
    check.add_argument("--until", metavar="WHEN", help="end of the verify window (default: now)")

    commands.add_parser("run", help="listen to the sources and store new posts (the listener)")

    export = commands.add_parser("export", help="write stored posts to a JSONL file")
    export.add_argument("--since", required=True, metavar="WHEN", help="30m, 2h, 1d or ISO 8601")
    export.add_argument("--until", metavar="WHEN", help="end of the window (default: now)")
    export.add_argument("--sources", metavar="A,B", help="source names or usernames (default all)")
    export.add_argument(
        "--origin", metavar="O,O", help="live, backfill and/or replay (default: all)"
    )
    export.add_argument("--out", default="-", help="output file (default: stdout)")
    export.add_argument(
        "--anonymise", action="store_true", help="synthetic sources and IDs, scrubbed text"
    )
    export.add_argument("--database-url", help="read from this database instead of DATABASE_URL")

    replay_p = commands.add_parser("replay", help="play a JSONL export into a separate database")
    replay_p.add_argument("file", type=Path)
    replay_p.add_argument(
        "--database-url",
        required=True,
        help="the replay database (never the live one; refused if it has live rows)",
    )
    pace = replay_p.add_mutually_exclusive_group()
    pace.add_argument("--speed", type=_speed, default=1.0, help="time factor, e.g. 10 or 10x")
    pace.add_argument("--as-fast-as-possible", action="store_true", help="no pacing (load test)")
    replay_p.add_argument(
        "--keep-time", action="store_true", help="keep original timestamps (default: rebase)"
    )

    health = commands.add_parser("health", help="ask a running listener for its health")
    health.add_argument("--url", help="default: http://HEALTH_HOST:HEALTH_PORT/health")

    gaz = commands.add_parser("gazetteer", help="load and query the PostGIS gazetteer")
    gaz_cmd = gaz.add_subparsers(dest="gazetteer_command", required=True)
    gaz_load = gaz_cmd.add_parser(
        "load", help="load КАТОТТГ + OSM boundaries/PBF + seeds into PostGIS"
    )
    gaz_load.add_argument(
        "--katottg",
        type=Path,
        default=Path("data/gazetteer/katottg.csv"),
        help="path to katottg.csv",
    )
    gaz_load.add_argument(
        "--boundaries",
        type=Path,
        default=Path("data/gazetteer/boundaries.geojson.gz"),
        help="optional path to boundaries.geojson.gz",
    )
    gaz_load.add_argument(
        "--osm-pbf",
        type=Path,
        default=Path("data/gazetteer/ukraine-latest.osm.pbf"),
        help="optional path to ukraine-latest.osm.pbf",
    )
    gaz_load.add_argument("--skip-osm", action="store_true", help="skip scanning the OSM PBF file")

    gaz_res = gaz_cmd.add_parser("resolve", help="resolve a single place name from the CLI")
    gaz_res.add_argument("name", help="place name in Ukrainian, Russian or English")
    gaz_res.add_argument("--kind", default="settlement", help="Place.kind (default: settlement)")
    gaz_res.add_argument("--parent", default=None, help="optional parent name (oblast/raion/city)")
    gaz_res.add_argument(
        "--part", default=None, help="optional compass part (N/NE/E/SE/S/SW/W/NW/center)"
    )

    gaz_banks = gaz_cmd.add_parser(
        "river-banks",
        help="derive/refresh Left & Right bank polygons for Ukrainian river cities in PostGIS",
    )
    gaz_banks.add_argument(
        "--osm-pbf",
        type=Path,
        default=Path("data/gazetteer/ukraine-latest.osm.pbf"),
        help="path to ukraine-latest.osm.pbf",
    )

    add_worker_subparser(commands)
    return parser


def _speed(value: str) -> float:
    try:
        speed = float(value.lower().removesuffix("x"))
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a speed: {value!r}") from None
    if speed <= 0:
        raise argparse.ArgumentTypeError("speed must be positive")
    return speed


def _load_settings() -> Settings | None:
    return load_or_report(get_settings, _CONFIG_HEADING)


def _load_telegram_settings() -> tuple[Settings, TelegramSettings] | None:
    """
    Load both main and Telegram settings, or return None (after printing errors) if either fails.
    """
    settings = _load_settings()
    if settings is None:
        return None
    tg = load_or_report(get_telegram_settings, _CONFIG_HEADING)
    return None if tg is None else (settings, tg)


def _load_observability() -> ObservabilitySettings | None:
    return load_or_report(ObservabilitySettings, _CONFIG_HEADING)


async def dispose(engine: AsyncEngine, limit_s: float = 5) -> None:
    """Shut down the connection pool, but don't hang on an unresponsive DB so the supervisor can
    restart us.
    """
    try:
        async with asyncio.timeout(limit_s):
            await engine.dispose()
    except TimeoutError:
        await engine.dispose(close=False)


@contextlib.asynccontextmanager
async def _engine(url: str) -> AsyncIterator[AsyncEngine]:
    engine = make_engine(url)
    try:
        yield engine
    finally:
        await dispose(engine)


def _lock(settings: Settings, role: SessionRole) -> SingletonLock:
    return SingletonLock(
        asyncpg_dsn(settings.database_url), role, heartbeat_s=settings.lock_heartbeat_seconds
    )


async def _sources_sync(path: Path, *, dry_run: bool) -> int:
    try:
        specs = load_sources_file(path)
    except (OSError, ValidationError) as exc:
        print(f"error: cannot load {path}: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    settings = _load_settings()
    if settings is None:
        return EXIT_CONFIG
    async with _engine(settings.database_url) as engine:
        try:
            plan = await sync_sources(engine, specs, dry_run=dry_run)
        except SyncError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_PROBLEMS

    for line in plan.describe():
        print(line)
    if dry_run and not plan.is_empty:
        print("(dry run: nothing written)")
    return EXIT_OK


async def _guarded(lock: SingletonLock, name: str, work: Callable[[], Awaitable[int]]) -> int:
    """Run a Telegram command while holding its session lock and translate errors to exit codes."""
    try:
        result = await run_locked(lock, work)
    except LockHeldError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_LOCK_HELD
    except LockLostError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_LOCK_LOST
    except (NotLoggedInError, SessionInvalidError, TelegramRateLimitedError, OSError) as exc:
        # OSError catches both an unreachable DB (for the lock) and Telegram network errors.
        print(f"error: {name}: {exc}", file=sys.stderr)
        return EXIT_PROBLEMS
    return result


async def _login(role: SessionRole) -> int:
    loaded = _load_telegram_settings()
    if loaded is None:
        return EXIT_CONFIG
    settings, tg = loaded

    async def work() -> int:
        result = await login(tg, role, flood_sleep_threshold=settings.flood_sleep_threshold)
        print(f"{role.value} session: {result.value} ({tg.session_path(role)})")
        return EXIT_OK

    return await _guarded(_lock(settings, role), "login", work)


async def _check(*, dry_run: bool, verify_since: str | None, until: str | None) -> int:
    now = datetime.now(UTC)
    window: tuple[datetime, datetime] | None = None
    try:
        if verify_since is not None:
            window = (parse_when(verify_since, now), parse_when(until, now) if until else now)
            if window[0] >= window[1]:
                raise ValueError("--verify-since must be before --until")
        elif until is not None:
            raise ValueError("--until needs --verify-since")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    loaded = _load_telegram_settings()
    if loaded is None:
        return EXIT_CONFIG
    settings, tg = loaded
    role = SessionRole.CHECK
    async with _engine(settings.database_url) as engine:

        async def work() -> int:
            async with open_directory(
                tg, role, flood_sleep_threshold=settings.flood_sleep_threshold
            ) as directory:
                report, written = await run_check(engine, directory, dry_run=dry_run)
                for line in report.lines:
                    print(line.describe())
                if not report.lines:
                    print("no active telegram sources (run `emap sources sync` first)")
                if dry_run:
                    print(f"(dry run: {len(report.writes)} peer id(s) not written)")
                elif written:
                    print(f"wrote {written} peer id(s)")

                ok = report.ok
                if window is not None:
                    since, end = window
                    print(f"verify {since.isoformat()} .. {end.isoformat()}")
                    results = await run_verify(engine, directory, report, since, end)
                    for res in results:
                        print(res.describe())
                    ok = ok and all(r.ok for r in results)
            return EXIT_OK if ok else EXIT_PROBLEMS

        return await _guarded(_lock(settings, role), "check", work)


async def _run() -> int:
    loaded = _load_telegram_settings()
    obs = _load_observability()
    if loaded is None or obs is None:
        return EXIT_CONFIG
    settings, tg = loaded
    configure_logging(obs)
    stop_telemetry = setup_telemetry(obs)
    engine = make_engine(
        settings.database_url, command_timeout_s=settings.db_command_timeout_seconds
    )

    async def work() -> int:
        # Check this under the lock before spinning up the registry or health server, so a deploy
        # that forgot `login` fails cleanly without leaving half-open connections around.
        if not tg.session_path(SessionRole.LISTENER).exists():
            raise NotLoggedInError(SessionRole.LISTENER)
        repo = RawMessageRepository(engine)
        for source_id, at in (await repo.latest_published()).items():
            metrics.note_published(source_id, at)
        writer = Writer(
            repo,
            flush_ms=settings.batch_flush_ms,
            batch_max=settings.batch_max,
            queue_max=settings.buffer_max,
            outage_max_s=settings.db_outage_max_seconds,
        )
        registry = SourceRegistry(
            engine,
            asyncpg_dsn(settings.database_url),
            reload_s=settings.sources_reload_seconds,
            # kick off backfill for newly added sources
            on_added=lambda added: backfiller.on_added(added),
        )
        backfiller = Backfiller(
            writer,
            repo,
            registry,
            initial_s=settings.backfill_initial_hours * 3600,
            max_gap_s=settings.backfill_max_gap_hours * 3600,
            reconcile_s=settings.reconcile_minutes * 60,
            flood_wait_max_s=settings.flood_wait_max_seconds,
        )
        source = TelegramSource(
            tg,
            flood_sleep_threshold=settings.flood_sleep_threshold,
            flood_wait_max_s=settings.flood_wait_max_seconds,
        )
        listener = Listener(
            source,
            writer,
            registry,
            shutdown_flush_s=settings.shutdown_flush_seconds,
            backfiller=backfiller,
        )
        probe = DbProbe(engine)
        metrics.bind(
            backlog=lambda: writer.backlog,
            capacity=writer.capacity,
            connected=lambda: None if source.monitor is None else source.monitor.connected,
            queue_depth=lambda: probe.depth,
        )
        health = Health(
            writer_failed=writer.failed.is_set,
            telegram_down_for=lambda: (
                None if source.monitor is None else source.monitor.disconnected_for
            ),
            db_last_ok=lambda: max((t for t in (writer.last_ok, probe.last_ok) if t), default=None),
            buffer=lambda: writer.backlog,
        )
        server = await serve(health, obs.health_host, obs.health_port) if obs.health_port else None
        probe_task = asyncio.create_task(probe.run(), name="db-probe")
        try:
            reason = await _with_stop_signals(listener)
        finally:
            probe_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await probe_task
            if server is not None:
                server.close()
        if reason is StopReason.STOPPED:
            return EXIT_OK
        print(f"error: run: {reason.value}", file=sys.stderr)
        return EXIT_PROBLEMS

    try:
        try:
            await refuse_mixed(engine, writing=Origin.LIVE)
        except WrongDatabaseError as exc:
            print(f"error: run: {exc}", file=sys.stderr)
            return EXIT_CONFIG
        return await _guarded(_lock(settings, SessionRole.LISTENER), "run", work)
    finally:
        await dispose(engine)
        stop_telemetry()


def _health(url: str | None) -> int:
    """Hit the listener's health endpoint (for Docker healthchecks): 0 on HTTP 200, otherwise 1."""
    if url is None:
        obs = _load_observability()
        if obs is None:
            return EXIT_CONFIG
        url = f"http://{obs.health_host}:{obs.health_port}/health"
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:  # noqa: S310 - local URL
            body = resp.read().decode()
            ok = resp.status == 200
    except urllib.error.HTTPError as exc:
        body, ok = exc.read().decode(errors="replace"), False
    except OSError as exc:  # usually connection refused because it's down or lost the lock
        body, ok = f"unreachable: {exc}", False
    print(body)
    return EXIT_OK if ok else EXIT_PROBLEMS


async def _with_stop_signals(listener: Listener) -> StopReason:
    # Handle SIGTERM (docker stop) and Ctrl+C gracefully on POSIX. Windows doesn't support
    # asyncio signal handlers, so Ctrl+C just cancels the task and runs the same cleanup.
    loop = asyncio.get_running_loop()
    handled: list[signal.Signals] = []
    if sys.platform != "win32":
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, listener.request_stop)
            handled.append(sig)
    try:
        return await listener.run()
    finally:
        for sig in handled:
            loop.remove_signal_handler(sig)


async def _export(args: argparse.Namespace) -> int:
    now = datetime.now(UTC)
    try:
        since = parse_when(args.since, now)
        until = parse_when(args.until, now) if args.until else now
        if since >= until:
            raise ValueError("--since must be before --until")
        origins = [Origin(o.strip()) for o in args.origin.split(",")] if args.origin else None
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    url = args.database_url
    if url is None:
        settings = _load_settings()
        if settings is None:
            return EXIT_CONFIG
        url = settings.database_url
    names = [s.strip() for s in args.sources.split(",")] if args.sources else None
    engine = make_engine(url)
    # This is a one-shot CLI writing a local file line by line, so sync file I/O is totally fine.
    with contextlib.ExitStack() as stack:
        out: TextIO = sys.stdout
        if args.out != "-":
            out = stack.enter_context(
                Path(args.out).open("w", encoding="utf-8", newline="\n")  # noqa: ASYNC230
            )
        try:
            count = await export(
                engine,
                out,
                since=since,
                until=until,
                sources=names,
                origins=origins,
                anonymise=args.anonymise,
            )
        except UnknownSourcesError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_CONFIG
        finally:
            await dispose(engine)
    print(f"exported {count} post(s)", file=sys.stderr)
    return EXIT_OK


async def _replay(args: argparse.Namespace) -> int:
    settings = Settings(_env_file=None, database_url=args.database_url)
    configure_logging(_load_observability() or ObservabilitySettings(_env_file=None))
    engine = make_engine(args.database_url, command_timeout_s=settings.db_command_timeout_seconds)
    try:
        try:
            job = await prepare_replay(
                engine,
                args.file,
                speed=None if args.as_fast_as_possible else args.speed,
                keep_time=args.keep_time,
                batch_flush_ms=settings.batch_flush_ms,
                batch_max=settings.batch_max,
                buffer_max=settings.buffer_max,
            )
        except (OSError, FileFormatError, WrongDatabaseError) as exc:
            print(f"error: replay: {exc}", file=sys.stderr)
            return EXIT_CONFIG
        result = await job.run(_with_stop_signals)
    finally:
        await dispose(engine)
    print(
        f"replayed {result.read} post(s): {result.inserted} new, {result.duplicates} duplicate, "
        f"{result.unwritten} unwritten, {result.seconds:.1f} s, {result.rate:.0f} msg/s"
    )
    if result.reason is StopReason.FINISHED and result.unwritten == 0:
        return EXIT_OK
    print(f"error: replay: {result.reason.value}", file=sys.stderr)
    return EXIT_PROBLEMS


async def _gazetteer_load(args: argparse.Namespace) -> int:
    from emap.gazetteer.loader import load_gazetteer

    settings = _load_settings()
    if settings is None:
        return EXIT_CONFIG
    if not args.katottg.exists():
        print(f"error: КАТОТТГ file not found: {args.katottg}", file=sys.stderr)
        return EXIT_CONFIG

    boundaries = args.boundaries if args.boundaries and args.boundaries.exists() else None
    osm_pbf = (
        None
        if args.skip_osm
        else (args.osm_pbf if args.osm_pbf and args.osm_pbf.exists() else None)
    )
    async with _engine(settings.database_url) as engine:
        stats = await load_gazetteer(
            engine,
            katottg_path=args.katottg,
            boundaries_path=boundaries,
            osm_pbf_path=osm_pbf,
        )
    print(
        f"loaded {stats.total_rows} gazetteer row(s): "
        f"katottg={stats.katottg_rows}, polygons={stats.with_polygons}, "
        f"osm_enriched={stats.osm_enriched}, extra_districts={stats.osm_extra_districts}, "
        f"extra_landmarks={stats.osm_extra_landmarks}, extra_streets={stats.osm_extra_streets}, "
        f"river_banks={stats.derived_river_banks}, seeds={stats.seed_rows}"
    )
    for lvl, cnt in sorted(stats.by_level.items()):
        print(f"  {lvl:14s} {cnt}")
    return EXIT_OK


async def _gazetteer_river_banks(args: argparse.Namespace) -> int:
    from emap.gazetteer.river_banks import sync_river_banks

    settings = _load_settings()
    if settings is None:
        return EXIT_CONFIG
    if not args.osm_pbf.exists():
        print(f"error: OSM PBF file not found: {args.osm_pbf}", file=sys.stderr)
        return EXIT_CONFIG
    async with _engine(settings.database_url) as engine:
        rows = await sync_river_banks(engine, args.osm_pbf)
    print(f"synced {len(rows)} derived river-bank zone(s):")
    for r in rows:
        print(
            f"  {r.name:30s} oblast={r.oblast_code} "
            f"centroid=({r.centroid.y:.4f}, {r.centroid.x:.4f}) geom={r.geometry.geom_type}"
        )
    return EXIT_OK


async def _gazetteer_resolve(args: argparse.Namespace) -> int:
    from emap.gazetteer.resolver import GazetteerResolver
    from emap.gazetteer.schemas import GeoExtractionInput, PlaceInput

    settings = _load_settings()
    if settings is None:
        return EXIT_CONFIG
    async with _engine(settings.database_url) as engine:
        resolver = GazetteerResolver(engine)
        extraction = GeoExtractionInput(
            places=[
                PlaceInput(
                    id="p1",
                    name=args.name,
                    kind=args.kind,
                    parent=args.parent,
                    part=args.part,
                )
            ]
        )
        res = await resolver.resolve_post(extraction)
    rp = res.places["p1"]
    payload = rp.model_dump(exclude={"geometry_geojson"})
    payload["elapsed_ms"] = res.elapsed_ms
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return EXIT_OK if rp.is_resolved else EXIT_PROBLEMS


def use_utf8_stdio() -> None:
    """Make sure stdout/stderr can print Cyrillic channel names without blowing up.

    On Windows, redirected stdout/stderr (pipes or files) defaults to the ANSI code page
    (cp1252), which chokes on Ukrainian text with ``UnicodeEncodeError``.
    """
    for stream in (sys.stdout, sys.stderr):
        is_utf8 = stream.encoding.lower().replace("-", "") == "utf8"
        if isinstance(stream, io.TextIOWrapper) and not is_utf8:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def main(argv: Sequence[str] | None = None) -> int:
    use_utf8_stdio()
    args = _build_parser().parse_args(argv)
    if args.command == "sources" and args.sources_command == "sync":
        return asyncio.run(_sources_sync(args.file, dry_run=args.dry_run))
    if args.command == "login":
        return asyncio.run(_login(args.session))
    if args.command == "check":
        return asyncio.run(
            _check(dry_run=args.dry_run, verify_since=args.verify_since, until=args.until)
        )
    if args.command == "run":
        try:
            return asyncio.run(_run())
        except KeyboardInterrupt:  # Windows Ctrl+C; task cancellation already ran cleanup
            return EXIT_OK
    if args.command == "health":
        return _health(args.url)
    if args.command == "export":
        return asyncio.run(_export(args))
    if args.command == "replay":
        try:
            return asyncio.run(_replay(args))
        except KeyboardInterrupt:
            return EXIT_PROBLEMS
    if args.command == "gazetteer" and args.gazetteer_command == "load":
        return asyncio.run(_gazetteer_load(args))
    if args.command == "gazetteer" and args.gazetteer_command == "resolve":
        return asyncio.run(_gazetteer_resolve(args))
    if args.command == "gazetteer" and args.gazetteer_command == "river-banks":
        return asyncio.run(_gazetteer_river_banks(args))
    if args.command == "worker":
        return dispatch_worker(args)
    raise AssertionError("unreachable: argparse enforces the subcommands")


if __name__ == "__main__":
    raise SystemExit(main())
