from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from .config import EmergentConfig, PiConfig
from .export import export_interaction
from .memory import MemoryConsolidator
from .offline import OfflineMaterialPackage
from .pi_loop import PiLoopDriver
from .runtime import EmergentRuntime
from .store import EmergentStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="emergent", description="Cosmogenesis — Emergent Harness V5")
    subparsers = parser.add_subparsers(dest="command", required=True)
    run = subparsers.add_parser("run", help="run one generic user interaction")
    goal = run.add_mutually_exclusive_group()
    goal.add_argument("--goal", help="original user goal")
    goal.add_argument("--goal-file", type=Path, help="UTF-8 file containing the original goal")
    run.add_argument("--constraint", action="append", default=[], help="non-omittable constraint; repeatable")
    run.add_argument("--workspace", type=Path, default=Path.cwd())
    run.add_argument("--records", type=Path, default=Path(os.environ.get("EMERGENT_RECORDS", "./emergent-records")))
    run.add_argument("--material-manifest", type=Path, help="offline material package JSON manifest")
    run.add_argument("--resume", metavar="INTERACTION_ID", help="resume an existing interaction from SQLite")
    run.add_argument("--no-memory", action="store_true", help="skip end-of-interaction memory consolidation")
    run.add_argument("--json", action="store_true", help="print the complete result JSON instead of only the answer")
    run.add_argument("--log-level", default="WARNING")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.WARNING),
        format="[%(asctime)s] %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    return run_interaction(args)


def run_interaction(args: argparse.Namespace) -> int:
    goal = args.goal
    if args.goal_file:
        goal = args.goal_file.read_text(encoding="utf-8")
    if not args.resume and not (goal and goal.strip()):
        raise SystemExit("run requires --goal/--goal-file, or --resume INTERACTION_ID")
    workspace = args.workspace.resolve()
    records = args.records.resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    records.mkdir(parents=True, exist_ok=True)
    config = EmergentConfig.from_env()
    store = EmergentStore(records / "emergent.db", config)
    store.recover_interrupted()
    interaction_id = args.resume or store.create_interaction(goal or "", constraints=args.constraint)
    pi_config = PiConfig.from_env(workspace, records)
    driver = PiLoopDriver(config, pi_config)
    material_source = OfflineMaterialPackage(args.material_manifest) if args.material_manifest else None
    runtime = EmergentRuntime(store, interaction_id, driver, material_source=material_source)
    try:
        runtime.run()
        if not args.no_memory:
            MemoryConsolidator(store, driver).consolidate(interaction_id)
        result = export_interaction(store, interaction_id, records / interaction_id)
    except KeyboardInterrupt:
        runtime.stop()
        store.stop(interaction_id, "interrupted by user")
        result = export_interaction(store, interaction_id, records / interaction_id)
    finally:
        store.close()
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif result.get("answer"):
        print(result["answer"])
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "completed" else 2
