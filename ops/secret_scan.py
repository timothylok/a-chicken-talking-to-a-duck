"""Pre-commit guard: block staged secrets. Prints only a redacted prefix, never the value.
A line may opt out with the marker `secret-scan: ignore` (e.g. a documented example)."""
import re
import subprocess
import sys

PATTERNS = {
    "slack-token": r"xox[abprs]-[A-Za-z0-9-]{10,}",
    "slack-app-token": r"xapp-[A-Za-z0-9-]{10,}",
    "github-token": r"(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})",
    "aws-key": r"AKIA[0-9A-Z]{16}",
    "private-key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "jwt": r"eyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}",
    "notion-key": r"(secret_[A-Za-z0-9]{30,}|ntn_[A-Za-z0-9]{30,})",
    "google-ical-private": r"calendar\.google\.com/calendar/ical/[^/\s]+/private-[0-9a-f]{20,}",
    "discord-webhook": r"discord(app)?\.com/api/webhooks/\d+/[A-Za-z0-9_-]{20,}",
    "healthchecks-ping": r"hc-ping\.com/[0-9a-f-]{30,}",
    "ntfy-topic-url": r"ntfy\.sh/[A-Za-z0-9_-]{12,}",
    "llm-api-key": r"sk-(ant-)?[A-Za-z0-9_-]{30,}",
    "bearer-literal": r"(?i)authorization[\"']?\s*[:=]\s*[\"']?Bearer\s+[A-Za-z0-9._-]{24,}",
    "generic-secret": r"(?i)(api[_-]?key|secret|token|passw(or)?d|ntfy[_-]?topic)[\"']?\s*[:=]\s*[\"'][A-Za-z0-9_\-+/=]{20,}[\"']",
}
SENSITIVE_FILE = re.compile(r"(^|/)(\.env(\..*)?|notion\.json|ntfy\.json|.*\.pem|.*\.key|.*\.p12|id_rsa.*)$")
SENSITIVE_OK = re.compile(r"\.env\.example$")
compiled = {k: re.compile(v) for k, v in PATTERNS.items()}


def git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout


problems = []
for f in git("diff", "--cached", "--name-only", "--diff-filter=AM").splitlines():
    if SENSITIVE_FILE.search(f) and not SENSITIVE_OK.search(f):
        problems.append(f"{f}: sensitive filename staged")

current = None
for line in git("diff", "--cached", "-U0", "--no-color").splitlines():
    if line.startswith("+++ b/"):
        current = line[6:]
    elif line.startswith("+") and not line.startswith("+++") and "secret-scan: ignore" not in line:
        for name, rx in compiled.items():
            m = rx.search(line)
            if m:
                problems.append(f'{current}: {name} (starts "{m.group(0)[:6]}", len {len(m.group(0))})')

if problems:
    print("pre-commit: possible secret(s) staged, commit blocked:", file=sys.stderr)
    for p in problems:
        print("  " + p, file=sys.stderr)
    print("Remove the value (use env/gitignored config) or add `secret-scan: ignore` to a harmless line.", file=sys.stderr)
    sys.exit(1)
