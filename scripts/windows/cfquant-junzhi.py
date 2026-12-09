"""Launch the pinned Junzhi bridge and acknowledge only its own model generation."""
import argparse
import getpass
import json
import os
import runpy
from pathlib import Path
from threading import Event, Thread


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "serve", "check", "status"))
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--qmt-root", type=Path)
    parser.add_argument("--exports", type=Path)
    args = parser.parse_args()

    helper = runpy.run_path(str(args.source / "research/junzhi/lite_local.py"))
    namespace = helper["prepare"].__globals__
    config_path = args.state / "config" / "launch.json"
    namespace.update(HERE=args.exports or args.state,
                     DEPLOYMENT=args.state / "runtime", CONFIG=config_path)
    if args.command == "prepare":
        if args.qmt_root is None:
            parser.error("prepare requires --qmt-root")
        config_path.parent.mkdir(parents=True, exist_ok=True)
        account = os.environ.pop("JUNZHI_DEPLOY_ACCOUNT", "")
        if account:
            getpass.getpass = lambda _prompt: account
        helper["prepare"](args.qmt_root, "CFQ_JUNZHI_LITE")
        return 0

    cfg = helper["settings"]()
    if args.command == "status":
        return helper["status"](cfg)
    if args.command == "check":
        return helper["check"](cfg, 15)

    from cfquant.qmt_strategy_deploy import PipeStrategyController

    identity = cfg["identity"]
    generation = identity["pipe_name"].rsplit("_", 1)[1]
    desired = {"enabled": True, "mode": "lite", "generation": generation, "runtime_key": generation}
    stop = Event()
    path = args.state / "runtime/status/cfquant_pipe_hub_status.json"

    def maintain():
        controller = PipeStrategyController()
        seen = None
        try:
            while not stop.wait(2):
                try:
                    current = json.loads(path.read_text(encoding="utf-8"))
                    route = current["qmt_channel_states"][identity["channels"]["normal"]]
                    instance = (route["tx"].get("instance_id"), route["tx"].get("connected_at")) if route["ready"] else None
                    if instance and instance != seen:
                        status = controller(identity, desired)
                        if status.get("state") == "running":
                            seen = instance
                except (OSError, KeyError, TypeError, ValueError, RuntimeError):
                    continue
        finally:
            controller.close()

    thread = Thread(target=maintain, name="cfquant-managed-model", daemon=True)
    thread.start()
    try:
        helper["serve"](cfg)
    finally:
        stop.set()
        thread.join(4)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
