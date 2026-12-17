"""Identify the loaded archive, interpreter and last service activation at startup."""
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree

# git archive and GitHub source tarballs expand this only for a commit.
REVISION = "$Format:%H$"


def windows_activation(xml, source, executable, config):
    service = ElementTree.parse(xml)
    pythonpath = service.find("./env[@name='PYTHONPATH']")
    if (pythonpath is None or Path(pythonpath.get("value", "")) != source
            or Path(service.findtext("executable", "")) != executable
            or service.findtext("arguments") != f'-m trading_server.cli run --config "{config}"'):
        return None
    return xml.stat().st_mtime


def nix_activation(profile, source, deps, config):
    # Follow the selected generation, not a build date or a service restart.
    link = profile.readlink()
    match = re.fullmatch(r"system-([0-9]+)-link", link.name)
    if not match:
        return None
    number = int(match[1])
    generation = profile.parent / link.name
    unit = Path("etc/systemd/system/trading-server.service")
    text = (generation / unit).read_text()
    command = next((s for s in text.splitlines() if s.startswith("ExecStart=")), "")
    if not command.endswith(f"/bin/trading-server run --config {config}"):
        return None
    wrapper = Path(command.split("=", 1)[1].split()[0])
    if f'export PYTHONPATH="{source}:{deps}"' not in wrapper.read_text(encoding="utf8"):
        return None
    # A later system switch can leave the trading package unchanged.
    stamp = profile.lstat().st_mtime
    while number > 1:
        previous = profile.parent / f"system-{number - 1}-link"
        if not previous.is_symlink():
            return None  # History was retired. Do not invent an activation date.
        if not (previous / unit).exists() or (previous / unit).read_text() != text:
            break
        stamp = previous.lstat().st_mtime
        generation = previous
        number -= 1
    return stamp


def runtime_release(config):
    source = Path(__file__).resolve().parents[1]
    prefix = Path(sys.prefix)
    executable = Path(sys.executable)
    commit = REVISION if re.fullmatch("[0-9a-f]{40}", REVISION) else None
    environment = f"python-{sys.version.split()[0]}"
    stamp = None
    try:
        if source.parent.parent.name == "app" and prefix.parent.name == "runtime":
            environment += "/" + prefix.name
            if commit and source.parent.name == commit:
                xml = source.parents[2] / "scripts" / "TradingServer.xml"
                stamp = windows_activation(xml, source, executable, config)
        elif source.parent == Path("/nix/store"):
            deps = next((Path(p) for p in sys.path if p.endswith("/site-packages")
                         and p.startswith("/nix/store/") and "-locked-dependencies/" in p), None)
            if deps:
                environment += "/" + deps.parts[3]
                stamp = nix_activation(Path("/nix/var/nix/profiles/system"), source, deps, config)
    except (OSError, ValueError, ElementTree.ParseError):
        pass  # Missing deployment evidence must not prevent gateway startup.
    return dict(source_commit=commit, environment_version=environment,
                deployed_at=datetime.fromtimestamp(stamp, timezone.utc).isoformat()
                if stamp is not None else None)
