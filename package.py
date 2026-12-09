"""Create a minimal plugin archive; never include local state or credentials."""
from hashlib import sha256
from shutil import copyfile
import tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

root = Path(__file__).resolve().parent
files = [".codex-plugin/plugin.json", "plugin.json", "mcp.json", "pyproject.toml", "uv.lock", "client.py", "business.py", "document_files.py", "regulator.py", "statement.py", "business_reports.py", "backup.py", "backup_sources.py", "documents.py", "ofd.py", "ledger.py", "browser_pairing.py", "connect_browser.py", "plugin_catalog.py", "server.py", "account_views.py", "account_view.js", "monitor.py", "skills/saby-presto/SKILL.md", "README.md", "BACKUPS.md", "ROADMAP.md", "LICENSE", "smoke.py"]
dist = root / "dist"
dist.mkdir(exist_ok=True)
version = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
archive = dist / f"saby-mcp-{version}.zip"
with ZipFile(archive, "w", ZIP_DEFLATED) as zipfile:
    for name in files:
        zipfile.write(root / name, name)
with ZipFile(archive) as zipfile:
    assert sorted(zipfile.namelist()) == sorted(files)
    for name in files:
        assert zipfile.read(name) == (root / name).read_bytes()
print(archive.name, sha256(archive.read_bytes()).hexdigest())
copyfile(archive, dist / "saby-mcp-latest.zip")
copyfile(archive, dist / "saby-presto-latest.zip")
