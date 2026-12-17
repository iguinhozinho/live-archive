"""Export the current working copy without importing its Git history."""

import argparse
from pathlib import Path
import re
import shutil
import subprocess


ROOT = Path(__file__).resolve().parents[1]
TOP_LEVEL = {
    ".dockerignore", ".env.example", ".gitattributes", ".gitignore",
    "Dockerfile", "README.md", "README.en.md", "docker-compose.yml", "compose.fbns-pilot.yml", "pyproject.toml", "requirements-direct.txt", "requirements.txt",
    "external_live_signals.example.json", "instagram_accounts.json.example",
    "safe-deploy.sh", "ops_check.sh",
    "deploy.sh", "deploy-dashboard.sh", "install-ttyd.sh",
    "deploy/systemd/dashboard.service", "deploy/systemd/live-archive.service", "deploy/systemd/telegram-bot.service",
    "deploy/systemd/ttyd.service", "deploy/systemd/weekly-report.service", "deploy/systemd/weekly-report.timer",
    "cookies/README.md",
    ".github/workflows/verify.yml", "LICENSE", "NOTICE",
    "docs/upstreams.md", "docs/realtime.md",
}
FRONTEND = {
    "frontend/.gitignore", "frontend/index.html", "frontend/package.json",
    "frontend/package-lock.json", "frontend/vite.config.js",
}
SECRET_PATTERN = re.compile(
    rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
    rb"|\bgh[pousr]_[A-Za-z0-9]{30,}\b"
    rb"|\b[0-9]{8,12}:AA[A-Za-z0-9_-]{25,}\b"
    rb"|\bAKIA[0-9A-Z]{16}\b"
    rb"|(?i:\bsessionid\s*[=:]\s*['\"]?[A-Za-z0-9%:_-]{32,})"
    rb"|(?im:^[ \t]*(?:IG_SESSION_ID|INSTAGRAM_SESSION_ID)[ \t]*=[ \t]*['\"]?[A-Za-z0-9%:_-]{20,})"
    rb"|(?im:^[ \t]*(?:IG_PASSWORD|TELEGRAM_BOT_TOKEN|PILOT_DASHBOARD_PASSWORD|DASHBOARD_ADMIN_PASSWORD)[ \t]*=[ \t]*(?!(?:os\.)?getenv\(|os\.environ\.get\()['\"]?\S{8,})"
)


def allowed(path: Path) -> bool:
    name = path.as_posix()
    return (
        name in TOP_LEVEL | FRONTEND
        or (path.parent in {Path("src/live_archive"), Path("src/live_archive/fbns_listener")} and path.suffix == ".py")
        or (path.parent == Path("tests") and path.suffix == ".py")
        or (path.parent == Path("frontend/src") and path.suffix in {".js", ".jsx", ".css"})
        or (path.parent == Path("frontend/tests") and path.suffix == ".js")
        or name == "scripts/export_public.py"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="New directory outside this checkout")
    destination = parser.parse_args().destination.resolve()
    if destination.exists() or destination.is_relative_to(ROOT):
        parser.error("destination must be a new directory outside this checkout")

    listing = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT,
    ).decode("utf-8")
    files = []
    names = set(listing.split("\0")) | {"scripts/export_public.py"}
    for name in sorted(names - {""}):
        relative = Path(name)
        source = ROOT / relative
        if not allowed(relative) or not source.is_file():
            continue
        if source.is_symlink() or source.resolve() != source:
            parser.error(f"unexpected linked source: {relative}")
        if SECRET_PATTERN.search(source.read_bytes()):
            parser.error(f"possible embedded credential: {relative}")
        files.append(relative)

    destination.mkdir()
    for relative in files:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, target)
    print(f"Exported {len(files)} files to {destination}; no Git history was copied.")


if __name__ == "__main__":
    main()
