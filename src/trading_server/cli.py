import argparse
import json
import signal
import time
from pathlib import Path

from .config import load


def main():
    import sys

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["run", "status", "stop", "doctor"])
    parser.add_argument("--config", required=True)
    parser.add_argument("--mode", choices=["gui", "headless"])
    parser.add_argument(
        "--seconds", type=float, default=0, help="Bounded offline smoke-run duration"
    )
    args = parser.parse_args()
    cfg = load(args.config)
    root = Path(cfg["runtime"])
    if args.command == "status":
        print((root / "status.json").read_text(encoding="utf-8"))
        return
    if args.command == "stop":
        status = json.loads((root / "status.json").read_text(encoding="utf-8"))
        (root / "stop-request.json").write_text(
            json.dumps({"instance_id": status["instance_id"]}), encoding="utf-8"
        )
        print(
            "Stop requested for current instance; verify status becomes stopping=true/STOPPED."
        )
        return
    if args.command == "doctor":
        from .doctor import report

        print(json.dumps(report(cfg), ensure_ascii=False, indent=2))
        return
    if args.mode:
        cfg["mode"] = args.mode
    from .bootstrap import prepare

    prepare(root)
    from .service import Runtime

    qapp = None
    if cfg.get("mode", "headless") == "gui":
        from vnpy.trader.ui import create_qapp

        qapp = create_qapp()
    runtime = Runtime(cfg)
    stopped = False

    def stop(*_):
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    started = time.monotonic()

    def poll():
        runtime.persist()
        return (
            stopped
            or runtime.stop_requested()
            or args.seconds > 0
            and time.monotonic() - started >= args.seconds
        )

    try:
        if qapp:
            from PySide6.QtCore import QTimer
            from vnpy.trader.ui import MainWindow

            class CentralWindow(MainWindow):
                # All native widgets remain intact. The shared Runtime owns
                # shutdown, so MainEngine is not closed twice by Qt and finally.
                def closeEvent(self, event):
                    qapp.quit()
                    event.accept()

            window = CentralWindow(runtime.main, runtime.main.event_engine)
            timer = QTimer()
            timer.timeout.connect(lambda: window.close() if poll() else None)
            timer.start(500)
            window.showMaximized()
            qapp.exec()
        else:
            while not poll():
                time.sleep(0.5)
    finally:
        runtime.close()


if __name__ == "__main__":
    main()
