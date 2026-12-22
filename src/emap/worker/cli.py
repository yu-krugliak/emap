"""Worker CLI subcommands (``emap worker run | once | expire | merge | health``)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import signal
import sys
import urllib.error
import urllib.request
from pathlib import Path

from emap.core.cli import EXIT_CONFIG, EXIT_OK, EXIT_PROBLEMS, load_or_report
from emap.core.settings import Settings, get_settings
from emap.db.session import asyncpg_dsn, make_engine
from emap.gazetteer.resolver import GazetteerResolver
from emap.observability import worker_metrics
from emap.observability.health import DbProbe, serve
from emap.observability.logs import configure_logging
from emap.observability.settings import ObservabilitySettings
from emap.observability.telemetry import setup_telemetry
from emap.worker.config import (
    DEFAULT_WORKER_CONFIG_FILE,
    WorkerConfig,
    WorkerEnvSettings,
    load_worker_config,
)
from emap.worker.expirer import EventExpirer
from emap.worker.gateway import ModelGateway
from emap.worker.merger import EventMerger
from emap.worker.notify import EVENTS_INSERTED_CHANNEL, QueueNotifier
from emap.worker.pipeline import WorkerPipeline
from emap.worker.protocols import ModelCallRecord
from emap.worker.repository import WorkerRepository
from emap.worker.runner import WorkerHealth, WorkerRunner
from emap.worker.stages.aggregator import EventAggregator
from emap.worker.stages.context import ContextLoader
from emap.worker.stages.credibility import CredibilityScorer
from emap.worker.stages.extraction import ExtractionStage
from emap.worker.stages.relevance import RelevanceStage

_CONFIG_HEADING = "configuration"


def _add_config_arg(parser: argparse.ArgumentParser, *, documented: bool = True) -> None:
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=(
            f"worker YAML config file (default: {DEFAULT_WORKER_CONFIG_FILE})"
            if documented
            else None
        ),
    )


def add_worker_subparser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    worker = commands.add_parser("worker", help="tg-worker message processing pipeline")
    worker_cmd = worker.add_subparsers(dest="worker_command", required=True)

    w_run = worker_cmd.add_parser(
        "run", help="run tg-worker continuously on the raw_messages queue"
    )
    _add_config_arg(w_run)

    w_once = worker_cmd.add_parser(
        "once", help="process currently queued raw_messages and exit (for replay/tests)"
    )
    _add_config_arg(w_once)
    w_once.add_argument("--limit", type=int, default=None, help="max messages to process")

    w_exp = worker_cmd.add_parser("expire", help="mark events past expires_at as is_expired=true")
    _add_config_arg(w_exp, documented=False)

    w_merge = worker_cmd.add_parser(
        "merge", help="merge pending identical events and update escalated trust"
    )
    _add_config_arg(w_merge)

    w_health = worker_cmd.add_parser("health", help="probe the running worker's /health endpoint")
    w_health.add_argument(
        "--url",
        default=None,
        help="health URL (default: http://<HEALTH_HOST>:<WORKER_HEALTH_PORT>/health)",
    )


def _load_core() -> Settings | None:
    return load_or_report(get_settings, _CONFIG_HEADING)


def _load_worker_env_and_cfg(
    config_override: Path | None,
) -> tuple[WorkerEnvSettings, WorkerConfig] | None:
    env = load_or_report(WorkerEnvSettings, _CONFIG_HEADING)
    if env is None:
        return None
    path = config_override or env.worker_config_file
    if not path.exists():
        print(f"error: worker config file not found: {path}", file=sys.stderr)
        return None
    cfg = load_or_report(lambda: load_worker_config(path), _CONFIG_HEADING)
    if cfg is None:
        return None
    return env, cfg


def _build_pipeline(
    repo: WorkerRepository,
    cfg: WorkerConfig,
    gateway: ModelGateway,
    stats: worker_metrics.LLMStatsTracker,
) -> WorkerPipeline:
    def _on_calls(calls: list[ModelCallRecord]) -> None:
        worker_metrics.record_model_calls(calls)
        stats.record(calls)

    return WorkerPipeline(
        repo=repo,
        config=cfg,
        context_loader=ContextLoader(repo, cfg.context),
        relevance=RelevanceStage(
            gateway,
            military_threshold=cfg.models.decision_military_threshold,
            civilian_threshold=cfg.models.decision_civilian_threshold,
        ),
        extractor=ExtractionStage(gateway),
        resolver=GazetteerResolver(repo.engine),
        aggregator=EventAggregator(repo, cfg, CredibilityScorer(cfg.credibility)),
        on_stage_duration=worker_metrics.record_stage,
        on_model_calls=_on_calls,
        on_processed=worker_metrics.record_processed,
    )


async def _worker_run(config_override: Path | None) -> int:
    settings = _load_core()
    if settings is None:
        return EXIT_CONFIG
    loaded = _load_worker_env_and_cfg(config_override)
    if loaded is None:
        return EXIT_CONFIG
    env, cfg = loaded

    obs = load_or_report(ObservabilitySettings, _CONFIG_HEADING)
    if obs is None:
        return EXIT_CONFIG

    # Default OTel service name is the listener's, so override it to tg-worker here.
    if obs.otel_service_name == "tg-listener":
        obs = obs.model_copy(update={"otel_service_name": "tg-worker"})

    configure_logging(obs)
    shutdown_telemetry = setup_telemetry(obs, enable_traces=True)

    engine = make_engine(
        settings.database_url,
        command_timeout_s=settings.db_command_timeout_seconds,
    )
    repo = WorkerRepository(engine)
    gateway = ModelGateway(cfg.models, env.openrouter_api_key.get_secret_value())
    dsn = asyncpg_dsn(settings.database_url)
    notifier = QueueNotifier(dsn)
    merge_notifier = QueueNotifier(dsn, channel=EVENTS_INSERTED_CHANNEL)
    merger = EventMerger(
        repo,
        cfg.merge,
        notifier=merge_notifier,
        on_merged=worker_metrics.record_merged,
    )
    stats = worker_metrics.LLMStatsTracker()
    pipeline = _build_pipeline(repo, cfg, gateway, stats)
    runner = WorkerRunner(
        repo=repo,
        pipeline=pipeline,
        config=cfg,
        notifier=notifier,
        merger=merger,
        stats_tracker=stats,
    )
    probe = DbProbe(engine)

    worker_metrics.bind_worker_gauges(
        inflight=lambda: runner.inflight_count,
        queue_depth=lambda: probe.depth,
        notifier_connected=lambda: notifier.connected,
    )

    health_server: asyncio.Server | None = None
    probe_task: asyncio.Task[None] | None = None

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, runner.stop)

    try:
        with contextlib.suppress(Exception):
            await probe.sample()
        probe_task = asyncio.create_task(probe.run(), name="worker-db-probe")
        if env.worker_health_port > 0:
            health = WorkerHealth(
                db_last_ok=lambda: probe.last_ok,
                inflight=lambda: runner.inflight_count,
                notifier_connected=lambda: notifier.connected,
                queue_depth=lambda: probe.depth,
                merge_notifier_connected=lambda: merger.notifier_connected,
            )
            health_server = await serve(health, obs.health_host, env.worker_health_port)
        await runner.run()
    finally:
        if health_server is not None:
            health_server.close()
            with contextlib.suppress(Exception):
                await health_server.wait_closed()
        if probe_task is not None:
            probe_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await probe_task
        await gateway.aclose()
        await engine.dispose()
        shutdown_telemetry()
    return EXIT_OK


async def _worker_once(config_override: Path | None, *, limit: int | None) -> int:
    settings = _load_core()
    if settings is None:
        return EXIT_CONFIG
    loaded = _load_worker_env_and_cfg(config_override)
    if loaded is None:
        return EXIT_CONFIG
    env, cfg = loaded

    configure_logging(ObservabilitySettings())
    engine = make_engine(settings.database_url)
    repo = WorkerRepository(engine)
    gateway = ModelGateway(cfg.models, env.openrouter_api_key.get_secret_value())
    stats = worker_metrics.LLMStatsTracker()
    pipeline = _build_pipeline(repo, cfg, gateway, stats)
    runner = WorkerRunner(repo=repo, pipeline=pipeline, config=cfg, stats_tracker=stats)

    try:
        outcomes = await runner.run_once(limit=limit)
    finally:
        await gateway.aclose()
        await engine.dispose()

    counts: dict[str, int] = {}
    for o in outcomes:
        counts[o.result] = counts.get(o.result, 0) + 1
    summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "queue empty"
    stats.log_summary(reason="once")
    print(f"processed {len(outcomes)} message(s): {summary}")
    print(stats.summary_line())
    return EXIT_OK


async def _worker_expire() -> int:
    settings = _load_core()
    if settings is None:
        return EXIT_CONFIG
    engine = make_engine(settings.database_url)
    try:
        expirer = EventExpirer(WorkerRepository(engine))
        count = await expirer.expire_once()
    finally:
        await engine.dispose()
    print(f"expired {count} event(s)")
    return EXIT_OK


async def _worker_merge(config_override: Path | None) -> int:
    settings = _load_core()
    if settings is None:
        return EXIT_CONFIG
    path = config_override or DEFAULT_WORKER_CONFIG_FILE
    if not path.exists():
        print(f"error: worker config file not found: {path}", file=sys.stderr)
        return EXIT_CONFIG
    cfg = load_or_report(lambda: load_worker_config(path), _CONFIG_HEADING)
    if cfg is None:
        return EXIT_CONFIG
    engine = make_engine(settings.database_url)
    try:
        merger = EventMerger(WorkerRepository(engine), cfg.merge)
        res = await merger.merge_all()
    finally:
        await engine.dispose()
    print(f"checked {res.checked} event(s), merged {res.merged} duplicate(s)")
    return EXIT_OK


def _worker_health(url: str | None) -> int:
    if url is None:
        obs = ObservabilitySettings()
        port_raw = os.environ.get("WORKER_HEALTH_PORT", "8082")
        port = int(port_raw) if port_raw.isdigit() else 8082
        url = f"http://{obs.health_host}:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310
            print(resp.read().decode("utf-8", errors="replace"))
            return EXIT_OK if resp.status == 200 else EXIT_PROBLEMS
    except urllib.error.HTTPError as exc:
        print(exc.read().decode("utf-8", errors="replace"))
        return EXIT_PROBLEMS
    except Exception as exc:
        print(f"health check failed: {exc}", file=sys.stderr)
        return EXIT_PROBLEMS


def dispatch_worker(args: argparse.Namespace) -> int:
    if args.worker_command == "run":
        try:
            return asyncio.run(_worker_run(args.config))
        except KeyboardInterrupt:
            return EXIT_OK
    if args.worker_command == "once":
        return asyncio.run(_worker_once(args.config, limit=args.limit))
    if args.worker_command == "expire":
        return asyncio.run(_worker_expire())
    if args.worker_command == "merge":
        return asyncio.run(_worker_merge(args.config))
    if args.worker_command == "health":
        return _worker_health(args.url)
    raise AssertionError("unreachable: argparse enforces worker subcommands")
