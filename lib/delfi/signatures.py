"""Turn raw shell commands and file paths into stable, stack-agnostic categories.

Nothing here is configured per project: the same rules recognise .NET, PHP,
Flutter, Node, Python, SQL, JVM, Go and Rust work, and anything unknown falls
back to a generic bucket instead of failing.
"""

from __future__ import annotations

import os
import re
import shlex

# Executables whose subcommand matters for the signature.
_SUBCOMMAND_TOOLS = {
    "dotnet", "flutter", "dart", "npm", "pnpm", "yarn", "bun", "npx", "cargo", "go",
    "git", "composer", "php", "python", "python3", "py", "uv", "poetry", "pip",
    "gradle", "gradlew", "mvn", "kubectl", "docker", "terraform", "az", "gh",
    "alembic", "flyway", "liquibase", "prisma", "rails", "bundle", "make",
}

_STACK = [
    (r"^(dotnet|msbuild|nuget|vstest\.console|xunit|nunit|sqlpackage)\b", "dotnet"),
    (r"^(flutter|dart|pub)\b", "flutter"),
    (r"^(php|composer|phpunit|phpstan|artisan|pest)\b|vendor/bin/", "php"),
    (r"^(npm|pnpm|yarn|bun|npx|node|tsc|jest|vitest|eslint|next|vite)\b", "node"),
    (r"^(python|python3|py|pytest|uv|poetry|pip|ruff|mypy|alembic|django-admin)\b|manage\.py", "python"),
    (r"^(sqlcmd|mysql|psql|sqlite3|flyway|liquibase|prisma)\b", "sql"),
    (r"^(gradle|gradlew|mvn|java|kotlinc)\b", "jvm"),
    (r"^(go)\b", "go"),
    (r"^(cargo|rustc)\b", "rust"),
    (r"^(xcodebuild|swift|pod)\b", "apple"),
    (r"^(docker|kubectl|terraform|az|aws|gcloud|helm)\b", "infra"),
]

# (regex on the normalized signature or the full command, action)
_ACTIONS = [
    (r"\bdotnet ef (database|migrations)\b|\bartisan migrate\b|\balembic (upgrade|downgrade)\b"
     r"|\bflyway\b|\bliquibase\b|\bprisma migrate\b|\bdb:migrate\b|\bmanage\.py migrate\b"
     r"|\bknex migrate\b|\bsqlpackage\b|^sqlcmd\b.*\s-i\s|^(mysql|psql)\b.*(<|\s-f\s)", "migration"),
    (r"\bdeploy\b|\bkubectl apply\b|\bdocker push\b|\bterraform apply\b|\baz webapp\b|\bgit push\b"
     r"|\bdotnet publish\b|\bnpm publish\b|\bflutter build (appbundle|ipa)\b", "deploy"),
    (r"\b(dotnet|flutter|dart|cargo|go|swift|mvn|gradle|gradlew) test\b|\bpytest\b|\bphpunit\b|\bpest\b"
     r"|\bartisan test\b|\b(npm|pnpm|yarn|bun)( run)? test\b|\bjest\b|\bvitest\b|\bvstest\b"
     r"|\bpython -m (pytest|unittest)\b|\bmvn (verify|test)\b", "test"),
    (r"\bdotnet build\b|\bmsbuild\b|\bflutter build\b|\bdart compile\b|\b(npm|pnpm|yarn|bun)( run)? build\b"
     r"|\bcargo build\b|\bgo build\b|\bmvn (package|install|compile)\b|\b(gradle|gradlew) (build|assemble)\b"
     r"|^make\b|^tsc\b|\bxcodebuild\b|\bcomposer install\b|\bdotnet restore\b", "build"),
    (r"\bflutter analyze\b|\bdart analyze\b|\beslint\b|\bphp -l\b|\bphpstan\b|\bmypy\b|\bruff\b"
     r"|\bdotnet format\b|\bcargo clippy\b|\bgo vet\b", "lint"),
]

CRITICAL_ACTIONS = {"migration", "deploy", "test", "build", "lint"}

_READ_ONLY = re.compile(
    r"^(ls|dir|cat|type|head|tail|less|more|grep|rg|ag|find|fd|tree|pwd|cd|echo|printf|which|where"
    r"|whoami|wc|stat|file|du|df|env|printenv|date|sort|uniq|cut|diff|cmp|jq|true|false"
    r"|get-childitem|get-content|select-string|get-location|delfi)$"
)
_READ_ONLY_GIT = re.compile(r"^git (status|log|diff|show|branch|remote|rev-parse|blame|ls-files|config --get)\b")

_SEGMENT_SPLIT = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=\S*$")


def _exe_name(token: str) -> str:
    base = re.split(r"[\\/]", token.strip("\"'"))[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1", ".sh"):
        if base.endswith(ext):
            base = base[: -len(ext)]
    return base


def _tokens(segment: str) -> list[str]:
    try:
        toks = shlex.split(segment, posix=True)
    except ValueError:
        toks = segment.split()
    while toks and _ENV_ASSIGN.match(toks[0]):
        toks.pop(0)
    if toks and toks[0] in ("sudo", "time", "nohup", "exec", "call", "&"):
        toks.pop(0)
    return toks


def segment_signature(segment: str) -> str:
    """'C:\\..\\MSBuild.exe Foo.vbproj /p:x' -> 'msbuild'; 'php artisan migrate --force' -> 'php artisan migrate'."""
    toks = _tokens(segment)
    if not toks:
        return ""
    exe = _exe_name(toks[0])
    parts = [exe]
    if exe in _SUBCOMMAND_TOOLS:
        for t in toks[1:]:
            if t.startswith("-") or t.startswith("/"):
                continue
            # Keep subcommands, drop file names and paths.
            if re.search(r"[\\/.]", t) and not t.endswith(".py"):
                break
            parts.append(t.lower())
            if len(parts) >= 3 or (exe not in ("php", "python", "python3", "py", "dotnet", "npm", "pnpm", "yarn", "bun")
                                   and len(parts) >= 2):
                break
    return " ".join(parts)


def masking_operators(command: str) -> list[str]:
    """Top-level `;`, `|` and `||` (outside quotes): with them the exit code is not the bet command's own.

    `&&` is fine: the chain fails as soon as any step fails.
    """
    ops, quote, i = [], None, 0
    while i < len(command):
        ch = command[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif command.startswith("&&", i):
            i += 2
            continue
        elif command.startswith("||", i):
            ops.append("||")
            i += 2
            continue
        elif ch == ";" or ch == "|":
            ops.append(ch)
        i += 1
    return ops


def _split_top(command: str) -> list[str]:
    """Split on &&, ||, ;, | outside quotes (a quoted `cd a && b` stays one piece)."""
    parts, buf, quote, i = [], [], None, 0
    while i < len(command):
        ch = command[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            buf.append(ch)
        elif command.startswith(("&&", "||"), i):
            parts.append("".join(buf))
            buf = []
            i += 2
            continue
        elif ch in ";|":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


_WRAPPER_FLAGS = {
    "cmd": ("/c", "/k"),
    "powershell": ("-command", "-c"),
    "pwsh": ("-command", "-c"),
    "bash": ("-c", "-lc"),
    "sh": ("-c", "-lc"),
    "zsh": ("-c", "-lc"),
}


def _unwrap(segment: str, depth: int = 0) -> list[str]:
    """`cmd /c "msbuild x.sln"`, `powershell -Command "..."`, `bash -c "..."` -> the inner command's segments."""
    toks = _tokens(segment)
    if depth >= 3 or not toks:
        return [segment]
    flags = _WRAPPER_FLAGS.get(_exe_name(toks[0]))
    if not flags:
        return [segment]
    for i, t in enumerate(toks[1:], start=1):
        if t.lower() in flags and i + 1 < len(toks):
            inner = " ".join(toks[i + 1:])
            return [s for part in _split_top(inner) for s in _unwrap(part, depth + 1)]
    return [segment]


def segments(command: str) -> list[str]:
    out = []
    for s in _split_top(command.strip()):
        out.extend(_unwrap(s))
    return out


def classify_command(command: str) -> dict:
    """Return the most significant segment of a command line.

    {'signature': 'dotnet test', 'action': 'test', 'stack': 'dotnet',
     'critical': True, 'read_only': False}
    """
    best = None
    all_read_only = True
    for seg in segments(command):
        sig = segment_signature(seg)
        if not sig:
            continue
        flat = " ".join(_tokens(seg)).lower()
        action = None
        for pattern, name in _ACTIONS:
            if re.search(pattern, sig) or re.search(pattern, flat):
                action = name
                break
        stack = "other"
        for pattern, name in _STACK:
            if re.search(pattern, sig):
                stack = name
                break
        read_only = bool(_READ_ONLY.match(sig.split(" ")[0])) or bool(_READ_ONLY_GIT.match(sig + " "))
        if not read_only:
            all_read_only = False
        info = {"signature": sig, "action": action or "run", "stack": stack,
                "critical": action in CRITICAL_ACTIONS, "read_only": read_only}
        if best is None or (info["critical"] and not best["critical"]) or (best["read_only"] and not read_only):
            best = info
    if best is None:
        return {"signature": "", "action": "run", "stack": "other", "critical": False, "read_only": True}
    best["read_only"] = all_read_only
    return best


def command_category(info: dict) -> str:
    return f"{info['action']}:{info['stack']}"


_EXT_STACK = {
    "dotnet": {".vb", ".cs", ".fs", ".vbproj", ".csproj", ".fsproj", ".sln", ".aspx", ".ascx", ".asax",
               ".ashx", ".asmx", ".master", ".cshtml", ".vbhtml", ".razor", ".config", ".resx", ".xaml"},
    "sql": {".sql"},
    "php": {".php", ".phtml", ".blade.php", ".twig"},
    "flutter": {".dart", ".arb"},
    "web": {".js", ".jsx", ".ts", ".tsx", ".vue", ".svelte", ".css", ".scss", ".less", ".html", ".htm"},
    "python": {".py", ".ipynb"},
    "jvm": {".java", ".kt", ".kts", ".gradle", ".scala"},
    "go": {".go"},
    "rust": {".rs"},
    "apple": {".swift", ".m", ".mm", ".plist"},
    "docs": {".md", ".rst", ".txt", ".adoc"},
    "config": {".json", ".yaml", ".yml", ".toml", ".ini", ".xml", ".env"},
}


def file_stack(path: str) -> str:
    name = os.path.basename(str(path)).lower()
    if name.endswith(".blade.php"):
        return "php"
    ext = os.path.splitext(name)[1]
    for stack, exts in _EXT_STACK.items():
        if ext in exts:
            return stack
    return "other"


def dominant_stack(paths: list[str]) -> str:
    counts: dict[str, int] = {}
    for p in paths:
        s = file_stack(p)
        counts[s] = counts.get(s, 0) + 1
    if not counts:
        return "unknown"
    # Prefer code over docs/config when both are present.
    ranked = sorted(counts.items(), key=lambda kv: (kv[0] in ("docs", "config", "other"), -kv[1]))
    return ranked[0][0]
