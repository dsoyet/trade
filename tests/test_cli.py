import json
import os
import subprocess
import sys

from conftest import configuration, wait_for


def test_headless_status_and_instance_scoped_stop(tmp_path):
    cfg = configuration(tmp_path, 0, native=True)
    config = cfg["_config_path"]
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    command = [sys.executable, "-m", "trading_server.cli"]
    process = subprocess.Popen(
        command + ["run", "--config", config, "--seconds", "10"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    path = tmp_path / "runtime" / "status.json"
    try:
        wait_for(lambda: path.exists(), 10)
        current = json.loads(path.read_text(encoding="utf-8"))
        assert current["environment_version"].startswith("python-")
        assert current["deployed_at"] is None
        assert "source_commit" in current
        assert current["pid"] > 0 and not current["stopping"] and current["readonly"]
        subprocess.run(
            command + ["stop", "--config", config],
            check=True,
            capture_output=True,
            env=env,
            timeout=5,
        )
        out, err = process.communicate(timeout=10)
        assert process.returncode == 0, (out, err)
        final = json.loads(path.read_text(encoding="utf-8"))
        assert final["stopping"] and not final["rpc_active"]
    finally:
        if path.exists():
            current = json.loads(path.read_text(encoding="utf-8"))
            (path.parent / "stop-request.json").write_text(
                json.dumps({"instance_id": current["instance_id"]}), encoding="utf-8"
            )
        if process.poll() is None:
            try:
                process.communicate(timeout=12)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
