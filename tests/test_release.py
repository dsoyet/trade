import sys
from pathlib import Path

from trading_server import release


def test_windows_reused_environment(tmp_path, monkeypatch):
    revision = "a" * 40
    prefix = tmp_path / "runtime" / ("b" * 40)
    source = tmp_path / "app" / revision / "src"
    executable = prefix / "Scripts" / "python.exe"
    config = tmp_path / "server-old.json"
    xml = tmp_path / "scripts" / "TradingServer.xml"
    xml.parent.mkdir()
    xml.write_text(f"""<service><executable>{executable}</executable>
        <env name="PYTHONPATH" value="{source}"/>
        <arguments>-m trading_server.cli run --config "{config}"</arguments></service>""")
    monkeypatch.setattr(release, "__file__", str(source / "trading_server" / "release.py"))
    monkeypatch.setattr(release, "REVISION", revision)
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "executable", str(executable))
    info = release.runtime_release(str(config))
    assert info["source_commit"] == revision
    assert info["environment_version"].endswith("/" + prefix.name)
    assert info["deployed_at"].endswith("+00:00")
    assert release.runtime_release(str(config)) == info
    assert release.runtime_release("stale.json")["deployed_at"] is None
    xml.write_text("<service>")
    assert release.runtime_release(str(config))["deployed_at"] is None


def test_generation_uses_matching_service(tmp_path, monkeypatch):
    profile = tmp_path / "system"
    monkeypatch.setattr(Path, "readlink", lambda self: Path("system-2-link"))
    monkeypatch.setattr(Path, "is_symlink", lambda self: True)
    profile.touch()
    wrapper = tmp_path / "bin" / "trading-server"
    wrapper.parent.mkdir()
    wrapper.write_text('export PYTHONPATH="source:deps"')
    for number in [1, 2]:
        unit = tmp_path / f"system-{number}-link/etc/systemd/system/trading-server.service"
        unit.parent.mkdir(parents=True)
        unit.write_text(f"ExecStart={wrapper.as_posix()} run --config config")
    previous = tmp_path / "system-1-link"
    assert release.nix_activation(profile, "source", "deps", "config") == previous.lstat().st_mtime
    assert release.nix_activation(profile, "source", "other", "config") is None
    assert release.nix_activation(profile, "source", "deps", "stale") is None
