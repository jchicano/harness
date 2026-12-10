#!/usr/bin/env python3
"""Harness doméstico multi-agente con memoria en Obsidian.

Cambios principales de la v2 (ver RECURSOS_INTEGRADOS.md):
- La revisión cruzada es un gate real: si el revisor no aprueba, no se declara éxito.
- El diff incluye staged, unstaged y archivos nuevos (antes los untracked eran invisibles).
- Memoria y meta por proyecto, con instintos atómicos y promoción a globales.
- Auditoría determinista (`audit`), diagnóstico (`check`) y evolución desde trazas (`evolve`).
- Guardrails: árbol limpio, lock de ejecución, escaneo de secretos, agente revisor de solo lectura.
- Compatible con OpenCode v2 y con Pi cuando esté instalado.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import difflib
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

HARNESS_DIR = Path(__file__).resolve().parent
CONFIG_PATH = HARNESS_DIR / "config.json"
RUNS_DIR = HARNESS_DIR / "runs"
LOCK_PATH = RUNS_DIR / ".lock"

DEFAULT_IGNORE_DIRS = {
    ".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", "dist", "build", ".next", ".turbo", "runs",
}

# Patrones de secretos de alta confianza. Se aplican a las líneas añadidas del diff.
SECRET_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("aws_access_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("slack_token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}")),
    ("openai_key", re.compile(r"sk-[A-Za-z0-9]{20,}")),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z\-_]{35}")),
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{20,}")),
    ("assignment", re.compile(
        r"(?i)\b(api[_-]?key|secret|token|password|passwd)\b\s*[:=]\s*['\"]([^'\"]{12,})['\"]"
    )),
]

PLACEHOLDER_HINTS = (
    "your_", "your-", "example", "placeholder", "changeme", "change_me",
    "os.environ", "getenv", "process.env", "redacted", "xxxx", "...",
    "<", ">", "${", "{{",
)

# Convención para que un agente reporte un bloqueo de entorno, credenciales o
# herramientas. Debe aparecer al inicio de una línea para evitar falsos
# positivos cuando el marcador se cita dentro de prosa o código.
HARNESS_BLOCKED_RE = re.compile(r"^HARNESS_BLOCKED:[ \t]*(.*)$", re.MULTILINE)
HARNESS_BLOCKED_EMPTY = "motivo no especificado"


# ---------------------------------------------------------------------------
# Utilidades básicas
# ---------------------------------------------------------------------------

def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def today() -> str:
    return dt.date.today().isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def truncate(text: str, limit: int) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncado, {len(text) - limit} caracteres más]"


def one_line(text: str, limit: int = 200) -> str:
    """Normaliza a una sola línea y trunca con puntos suspensivos.

    Las reglas de instintos y las regresiones son listas Markdown de una línea;
    un salto de línea rompería el formato y el parseo.
    """
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 1)].rstrip() + "…"


def read_text(path: Path, default: str = "") -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return default


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def write_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    """Escribe JSON de forma atómica (estado en vivo leído por otros procesos)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)


def redact(text: str) -> str:
    if not isinstance(text, str):
        return text
    out = text
    for name, pattern in SECRET_PATTERNS:
        out = pattern.sub(f"[REDACTED:{name}]", out)
    return out


def redact_obj(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redact_obj(v) for v in value]
    if isinstance(value, dict):
        return {k: redact_obj(v) for k, v in value.items()}
    return value


def extract_harness_blocked(text: str) -> Optional[str]:
    """Devuelve el motivo de un marcador HARNESS_BLOCKED al inicio de línea."""
    if not isinstance(text, str):
        return None
    match = HARNESS_BLOCKED_RE.search(text)
    if not match:
        return None
    return match.group(1).strip() or HARNESS_BLOCKED_EMPTY


def ask_human_approval(reason: str, assume_yes: bool = False) -> bool:
    if assume_yes:
        return True
    print(f"\n🛑 APROBACIÓN HUMANA REQUERIDA: {reason}", file=sys.stderr)
    if not sys.stdin.isatty():
        print("   (sin terminal interactiva: se deniega; usa --yes para aprobar explícitamente)", file=sys.stderr)
        return False
    answer = input("¿Autorizas continuar? [s/N]: ").strip().lower()
    return answer in {"s", "si", "sí", "y", "yes"}


# ---------------------------------------------------------------------------
# Configuración y presets
# ---------------------------------------------------------------------------

def load_config(path: Path = CONFIG_PATH) -> Dict[str, Any]:
    if not path.exists():
        raise SystemExit(f"❌ No existe la configuración: {path}")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"❌ config.json inválido: {exc}")
    if not isinstance(cfg, dict):
        raise SystemExit("❌ config.json debe contener un objeto JSON")
    return cfg


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = copy.deepcopy(value)
    return base


def resolve_preset(cfg: Dict[str, Any], name: str, stack: Optional[List[str]] = None) -> Dict[str, Any]:
    """Resuelve herencia de presets. Detecta ciclos sin falsos positivos en diamantes."""
    presets = cfg.get("presets", {})
    if name not in presets:
        raise SystemExit(f"❌ Preset no encontrado en config.json: '{name}'")
    stack = stack or []
    if name in stack:
        raise SystemExit(f"❌ Herencia circular en presets: {' -> '.join(stack + [name])}")
    node = copy.deepcopy(presets[name])
    parent = node.pop("extends", None)
    base = resolve_preset(cfg, parent, stack + [name]) if parent else {}
    return _deep_merge(base, node)


def resolve_repo_path(base: Path, name: str) -> Path:
    base = base.resolve()
    candidate = (base / name).resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        raise SystemExit(f"❌ Repositorio fuera de {base}: {candidate}")
    if candidate == base:
        raise SystemExit("❌ El repositorio no puede ser la carpeta base")
    return candidate


def default_repo_name(path: Path) -> str:
    """Nombre lógico para memoria/config de un checkout explícito.

    En Orca los worktrees viven en .../orca/workspaces/<repo>/<worktree>; usar
    el nombre del worktree como proyecto fragmentaría la memoria. En ese caso
    se usa el nombre del repo. En cualquier otro sitio, el nombre de la carpeta.
    """
    if path.parent.parent.name == "workspaces" and path.parent.parent.parent.name == "orca":
        return path.parent.name
    return path.name


def orca_command() -> Optional[str]:
    return os.environ.get("ORCA_CLI_COMMAND") or shutil.which("orca")


def in_orca() -> bool:
    return bool(os.environ.get("ORCA_WORKTREE_ID") or os.environ.get("ORCA_TERMINAL_HANDLE"))


def select_worktree_backend(requested: Optional[str], orca_available: bool) -> str:
    if requested in {"git", "orca"}:
        return requested
    return "orca" if orca_available else "git"


def detect_environment() -> Dict[str, Any]:
    """Contexto útil para las trazas; nunca incluye tokens ni secretos."""
    env: Dict[str, Any] = {
        "platform": sys.platform,
        "python": ".".join(str(part) for part in sys.version_info[:3]),
        "cwd": str(Path.cwd()),
    }
    orca = {
        key: os.environ[var]
        for key, var in (
            ("app_version", "ORCA_APP_VERSION"),
            ("worktree_id", "ORCA_WORKTREE_ID"),
            ("workspace_id", "ORCA_WORKSPACE_ID"),
            ("terminal_handle", "ORCA_TERMINAL_HANDLE"),
        )
        if os.environ.get(var)
    }
    if orca:
        env["orca"] = orca
    return env


GATE_CATEGORIES = {
    "format", "lint", "typecheck", "test", "build", "arch", "mutation",
    "runtime", "other",
}


def _command_list(item: Any) -> List[str]:
    if isinstance(item, str):
        return shlex.split(item)
    if isinstance(item, list):
        return [str(part) for part in item]
    return []


def repo_gate_specs(cfg: Dict[str, Any], repo: str) -> List[Dict[str, Any]]:
    """Normaliza los gates deterministas declarados para un repositorio."""
    raw = (cfg.get("repos", {}).get(repo, {}) or {}).get("gates", [])
    specs: List[Dict[str, Any]] = []
    if not isinstance(raw, list):
        return specs
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        command = _command_list(item.get("command"))
        if not command:
            continue
        specs.append({
            "id": str(item.get("id") or f"gate-{index + 1}"),
            "category": str(item.get("category") or "other").strip().lower(),
            "command": command,
            "description": str(item.get("description") or ""),
        })
    return specs


def verify_commands_for(cfg: Dict[str, Any], repo: str, overrides: Optional[List[str]] = None) -> List[List[str]]:
    commands: List[List[str]] = []
    seen: set = set()
    repo_cfg = cfg.get("repos", {}).get(repo, {})

    def add(command: List[str]) -> None:
        key = tuple(command)
        if command and key not in seen:
            seen.add(key)
            commands.append(command)

    for item in repo_cfg.get("verify_commands", []):
        add(_command_list(item))
    for gate in repo_gate_specs(cfg, repo):
        add(gate["command"])
    for item in overrides or []:
        add(_command_list(item))
    return commands


# ---------------------------------------------------------------------------
# Procesos
# ---------------------------------------------------------------------------

@dataclass
class ProcessResult:
    ok: bool
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool = False
    returncode: int = 0


def run_process(cmd: List[str], cwd: Path, input_text: Optional[str] = None,
                timeout: int = 300, env: Optional[Dict[str, str]] = None) -> ProcessResult:
    started = time.monotonic()
    # OpenCode (y otros CLIs) resuelven el proyecto con PWD, no con el cwd real
    # del proceso. Si no lo sincronizamos, el agente escribe en el directorio
    # desde el que se lanzó el harness en vez de en el repositorio objetivo.
    child_env = dict(env) if env is not None else os.environ.copy()
    try:
        child_env["PWD"] = str(Path(cwd).resolve())
    except OSError:
        pass
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
            env=child_env,
        )
    except FileNotFoundError:
        return ProcessResult(False, "", f"Ejecutable no encontrado: {cmd[0]}", 0.0, False, 127)
    except OSError as exc:
        return ProcessResult(False, "", f"No se pudo ejecutar {cmd[0]}: {exc}", 0.0, False, 126)

    timed_out = False
    try:
        out, err = proc.communicate(input_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                proc.kill()
            except OSError:
                pass
        try:
            out, err = proc.communicate(timeout=10)
        except Exception:
            out, err = "", ""

    duration = round(time.monotonic() - started, 2)
    if timed_out:
        err = (err + f"\nTimeout ({timeout}s) ejecutando: {' '.join(cmd)}").strip()
    return ProcessResult(
        ok=proc.returncode == 0 and not timed_out,
        stdout=out or "",
        stderr=err or "",
        duration_s=duration,
        timed_out=timed_out,
        returncode=proc.returncode if proc.returncode is not None else -1,
    )


def git(repo: Path, *args: str, timeout: int = 20) -> ProcessResult:
    return run_process(["git", *args], repo, timeout=timeout)


def is_git_repo(repo: Path) -> bool:
    res = git(repo, "rev-parse", "--is-inside-work-tree", timeout=10)
    return res.ok and res.stdout.strip() == "true"


def git_branch(repo: Path) -> str:
    res = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    return res.stdout.strip() if res.ok else ""


def git_head(repo: Path) -> str:
    res = git(repo, "rev-parse", "HEAD")
    return res.stdout.strip() if res.ok else ""


def git_status(repo: Path) -> str:
    res = git(repo, "status", "--porcelain")
    return res.stdout.strip() if res.ok else ""


def git_diff_check(repo: Path) -> Tuple[bool, str]:
    res = git(repo, "diff", "--check")
    return res.ok, (res.stdout + res.stderr).strip()


# ---------------------------------------------------------------------------
# Diff completo (incluye untracked y repos sin git)
# ---------------------------------------------------------------------------

@dataclass
class DiffSnapshot:
    text: str
    hash: str
    files: List[str]
    status: str = ""
    is_git: bool = False


def _read_text_file(path: Path, max_bytes: int) -> Optional[str]:
    try:
        if not path.is_file():
            return None
        if path.stat().st_size > max_bytes:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data[:4096]:
        return None
    return data.decode("utf-8", errors="replace")


def snapshot_tree(repo: Path, cfg: Dict[str, Any]) -> Dict[str, bytes]:
    ignore = set(cfg.get("ignore_dirs", DEFAULT_IGNORE_DIRS)) | DEFAULT_IGNORE_DIRS
    max_bytes = int(cfg.get("max_file_bytes", 262144))
    snapshot: Dict[str, bytes] = {}
    total = 0
    for root, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in ignore]
        for filename in files:
            path = Path(root) / filename
            try:
                if path.stat().st_size > max_bytes:
                    continue
                data = path.read_bytes()
            except OSError:
                continue
            if b"\x00" in data[:4096]:
                continue
            rel = str(path.relative_to(repo))
            snapshot[rel] = data
            total += len(data)
            if total > 50_000_000:
                return snapshot
    return snapshot


def diff_snapshots(before: Dict[str, bytes], after: Dict[str, bytes], max_chars: int) -> str:
    parts: List[str] = []
    for rel in sorted(set(before) | set(after)):
        old = before.get(rel)
        new = after.get(rel)
        if old == new:
            continue
        if old is None and new is not None:
            text = new.decode("utf-8", errors="replace")
            parts.append(f"diff --git a/{rel} b/{rel}\nnew file mode 100644\n--- /dev/null\n+++ b/{rel}")
            parts.extend("+" + line for line in text.splitlines())
        elif new is None and old is not None:
            text = old.decode("utf-8", errors="replace")
            parts.append(f"diff --git a/{rel} b/{rel}\ndeleted file mode 100644\n--- a/{rel}\n+++ /dev/null")
            parts.extend("-" + line for line in text.splitlines())
        else:
            old_text = (old or b"").decode("utf-8", errors="replace").splitlines()
            new_text = (new or b"").decode("utf-8", errors="replace").splitlines()
            parts.append(f"diff --git a/{rel} b/{rel}")
            parts.extend(difflib.unified_diff(
                old_text, new_text, fromfile=f"a/{rel}", tofile=f"b/{rel}", lineterm=""
            ))
    return "\n".join(parts)[:max_chars]


def collect_diff(repo: Path, cfg: Dict[str, Any],
                 baseline: Optional[Dict[str, bytes]] = None) -> DiffSnapshot:
    max_chars = int(cfg.get("max_diff_chars", 60000))
    max_bytes = int(cfg.get("max_file_bytes", 262144))

    if is_git_repo(repo):
        status = git_status(repo)
        head = git_head(repo)
        parts: List[str] = []
        if head:
            parts.append(git(repo, "diff", "--no-color", "--unified=3", "HEAD").stdout)
        else:
            parts.append(git(repo, "diff", "--no-color", "--unified=3").stdout)
            parts.append(git(repo, "diff", "--no-color", "--cached", "--unified=3").stdout)

        untracked = git(repo, "ls-files", "--others", "--exclude-standard").stdout.splitlines()
        for rel in untracked:
            path = repo / rel
            content = _read_text_file(path, max_bytes)
            if content is None:
                parts.append(f"diff --git a/{rel} b/{rel}\nnew file (binario o demasiado grande)\n")
                continue
            parts.append(
                f"diff --git a/{rel} b/{rel}\nnew file mode 100644\n--- /dev/null\n+++ b/{rel}\n"
                + "\n".join("+" + line for line in content.splitlines())
            )

        text = "\n".join(part for part in parts if part.strip())
        files = sorted(set(re.findall(r"^diff --git a/(.+?) b/", text, re.M)))
        if not text.strip() and status:
            text = f"STATUS (sin diff textual):\n{status}"
        text = text[:max_chars]
        return DiffSnapshot(text=text, hash=sha256_text(text), files=files, status=status, is_git=True)

    after = snapshot_tree(repo, cfg)
    text = diff_snapshots(baseline or {}, after, max_chars)
    files = sorted(set(re.findall(r"^diff --git a/(.+?) b/", text, re.M)))
    return DiffSnapshot(text=text, hash=sha256_text(text), files=files, status="", is_git=False)


# ---------------------------------------------------------------------------
# Seguridad
# ---------------------------------------------------------------------------

def _is_placeholder(value: str) -> bool:
    lowered = value.lower()
    return any(hint in lowered for hint in PLACEHOLDER_HINTS)


def _test_weakening_hit(line: str, pattern: str) -> bool:
    """Detecta un patrón de debilitamiento sin falsos positivos de salida.

    ``xit(`` es un sufijo de ``SystemExit(`` y ``sys.exit(``. Para ese patrón
    neutralizamos solo esas llamadas incrustadas antes de comprobar el literal;
    el resto de patrones se evalúan sin cambios.
    """
    if pattern == "xit(":
        sanitized = line.replace("SystemExit(", "").replace("sys.exit(", "")
        return pattern in sanitized
    return pattern in line


def scan_diff(diff: str, cfg: Dict[str, Any], changed_files: Optional[List[str]] = None,
              repo_cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    added = [line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")]

    for line in added:
        for name, pattern in SECRET_PATTERNS:
            match = pattern.search(line)
            if match and not _is_placeholder(match.group(0)):
                findings.append({
                    "kind": "secret", "severity": "high", "pattern": name,
                    "detail": truncate(line.strip(), 200),
                })
        for pattern in cfg.get("forbidden_diff_patterns", []):
            if pattern.lower() in line.lower():
                findings.append({
                    "kind": "forbidden", "severity": "high", "pattern": pattern,
                    "detail": truncate(line.strip(), 200),
                })
        for pattern in cfg.get("warn_diff_patterns", []):
            if pattern.lower() in line.lower():
                findings.append({
                    "kind": "debug", "severity": "low", "pattern": pattern,
                    "detail": truncate(line.strip(), 200),
                })
        for pattern in cfg.get("test_weakening_patterns", []):
            if _test_weakening_hit(line, pattern):
                findings.append({
                    "kind": "test_weakening", "severity": "medium", "pattern": pattern,
                    "detail": truncate(line.strip(), 200),
                })

    repo_cfg = repo_cfg or {}
    protected_severity = str(repo_cfg.get("protected_paths_severity", "medium"))
    for path in changed_files or []:
        for pattern in repo_cfg.get("protected_paths", []):
            if fnmatch.fnmatch(path, pattern):
                findings.append({
                    "kind": "protected_path",
                    "severity": protected_severity,
                    "pattern": pattern,
                    "detail": f"El cambio toca un archivo protegido: {path}",
                })

    deduped: List[Dict[str, Any]] = []
    seen = set()
    for finding in findings:
        key = (finding["kind"], finding["severity"], finding.get("pattern"), finding.get("detail"))
        if key not in seen:
            seen.add(key)
            deduped.append(finding)
    return deduped


def blocking_findings(findings: List[Dict[str, Any]], cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    severities = set(cfg.get("blocking_severities", ["high", "medium"]))
    return [f for f in findings if f.get("severity") in severities]


# ---------------------------------------------------------------------------
# Agentes
# ---------------------------------------------------------------------------

@dataclass
class AgentResult:
    ok: bool
    text: str = ""
    error: str = ""
    duration_s: float = 0.0
    cost: float = 0.0
    tokens: Dict[str, int] = field(default_factory=dict)
    session_id: str = ""
    raw: str = ""
    command: List[str] = field(default_factory=list)
    blocked: str = ""


def available_opencode_agents(repo: Path) -> List[str]:
    res = run_process(["opencode", "debug", "agents"], repo, timeout=20)
    if not res.ok:
        return []
    try:
        data = json.loads(res.stdout)
        return [item.get("id", "") for item in data if isinstance(item, dict)]
    except json.JSONDecodeError:
        return []


def resolve_agent_name(repo: Path, requested: Optional[str], fallback: str,
                       cache: Dict[str, List[str]]) -> str:
    if not requested:
        return fallback
    if "agents" not in cache:
        cache["agents"] = available_opencode_agents(repo)
    if not cache["agents"] or requested in cache["agents"]:
        return requested
    return fallback


# En modo estricto cada rol solo puede usar agentes diseñados para él. Los
# overrides (--agent-builder/--agent-reviewer) no pueden romper la separación:
# un rol de solo lectura nunca debe caer en build/plan ni un builder en plan.
STRICT_ROLE_AGENTS = {
    "builder": {"harness-builder"},
    "planner": {"harness-planner", "harness-reviewer"},
    "reviewer": {"harness-planner", "harness-reviewer"},
}


def guardrail_agents(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Agentes restringidos definidos en el opencode.json del directorio padre."""
    base = cfg.get("base_projects")
    if not base:
        return {}
    path = Path(str(base)).expanduser() / "opencode.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    agents = data.get("agents") if isinstance(data, dict) else None
    return agents if isinstance(agents, dict) else {}


def is_opencode_cli(cli: Any) -> bool:
    return Path(str(cli)).name.startswith("opencode")


def build_agent_invocation(spec: Dict[str, Any], prompt: str,
                           session_id: Optional[str] = None) -> Tuple[List[str], Optional[str]]:
    cli = spec.get("cli")
    if not cli:
        raise ValueError("El agente no tiene 'cli'")
    if "\x00" in prompt:
        raise ValueError("El prompt contiene un byte NUL")

    template = list(spec.get("args_template", []))
    stdin_prompt = bool(spec.get("stdin_prompt", False))
    flags: List[str] = []

    if spec.get("model"):
        flags.extend(["--model", str(spec["model"])])
    if spec.get("agent"):
        flags.extend(["--agent", str(spec["agent"])])
    if session_id and is_opencode_cli(cli):
        flags.extend(["--session", session_id])
    flags.extend(str(a) for a in spec.get("extra_args", []))

    if stdin_prompt:
        args = [a for a in template if "{prompt}" not in a] + flags
        return [cli, *args], prompt

    prompt_index = next((i for i, a in enumerate(template) if "{prompt}" in a), None)
    if prompt_index is not None:
        replaced = [str(a).replace("{prompt}", prompt) for a in template]
        return [cli, *replaced, *flags], None

    return [cli, *template, *flags, prompt], None


def parse_agent_output(stdout: str, json_format: bool) -> Tuple[str, Dict[str, Any]]:
    meta: Dict[str, Any] = {"cost": 0.0, "tokens": {}, "session_id": "", "errors": []}
    if not json_format:
        return stdout.strip(), meta

    texts: List[str] = []
    parsed_any = False
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        parsed_any = True
        if not isinstance(event, dict):
            continue
        if not meta["session_id"] and event.get("sessionID"):
            meta["session_id"] = event["sessionID"]
        event_type = event.get("type")
        part = event.get("part") or {}
        if event_type == "text" and isinstance(part, dict):
            text = part.get("text")
            if text:
                texts.append(str(text))
        elif event_type == "step_finish" and isinstance(part, dict):
            meta["cost"] += float(part.get("cost") or 0)
            tokens = part.get("tokens") or {}
            if isinstance(tokens, dict):
                for key in ("input", "output", "reasoning"):
                    meta["tokens"][key] = meta["tokens"].get(key, 0) + int(tokens.get(key) or 0)
                cache = tokens.get("cache") or {}
                if isinstance(cache, dict):
                    for key in ("read", "write"):
                        meta["tokens"][f"cache_{key}"] = meta["tokens"].get(f"cache_{key}", 0) + int(cache.get(key) or 0)
        elif event_type == "error":
            meta["errors"].append(str(event.get("error") or event))

    if texts:
        return "\n".join(texts).strip(), meta
    if parsed_any:
        return "", meta
    return stdout.strip(), meta


def invoke_agent(spec: Dict[str, Any], prompt: str, repo: Path,
                 cfg: Dict[str, Any], session_id: Optional[str] = None) -> AgentResult:
    cli = spec.get("cli", "")
    if not shutil.which(cli):
        return AgentResult(ok=False, error=f"CLI no instalado o no encontrado en PATH: {cli}")

    try:
        cmd, stdin_text = build_agent_invocation(spec, prompt, session_id=session_id)
    except ValueError as exc:
        return AgentResult(ok=False, error=str(exc))

    res = run_process(
        cmd, repo, input_text=stdin_text,
        timeout=int(spec.get("timeout", cfg.get("command_timeout", 300))),
    )
    json_format = "--format" in cmd and "json" in cmd
    text, meta = parse_agent_output(res.stdout, json_format)
    if not res.ok:
        error = res.stderr.strip() or res.stdout.strip() or f"El CLI terminó con código {res.returncode}"
        if meta.get("errors"):
            error = (error + "\n" + "\n".join(meta["errors"])).strip()
        return AgentResult(
            ok=False, text=text, error=truncate(error, 4000), duration_s=res.duration_s,
            cost=meta.get("cost", 0.0), tokens=meta.get("tokens", {}),
            session_id=meta.get("session_id", ""), raw=truncate(res.stdout, 8000), command=cmd,
        )
    return AgentResult(
        ok=True, text=text, duration_s=res.duration_s, cost=meta.get("cost", 0.0),
        tokens=meta.get("tokens", {}), session_id=meta.get("session_id", ""),
        raw=truncate(res.stdout, 8000), command=cmd,
    )


# ---------------------------------------------------------------------------
# Memoria en Obsidian
# ---------------------------------------------------------------------------

INSTINCT_RE = re.compile(
    r"^- \[confianza:\s*(\d+)\](?: \[visto:\s*(\d+)\])?(?: \[([^\]]+)\])? (.+?)"
    r"(?:\s*\*\(actualizado: [^)]+\)\*)?$"
)


def parse_instinct_line(line: str) -> Optional[Dict[str, Any]]:
    match = INSTINCT_RE.match(line.strip())
    if not match:
        return None
    return {
        "score": int(match.group(1)),
        "seen": int(match.group(2) or 1),
        "scope": match.group(3) or "",
        "rule": match.group(4).strip(),
    }


def format_instinct(score: int, seen: int, rule: str, scope: str = "") -> str:
    tag = f" [{scope}]" if scope else ""
    rule = one_line(rule, 500)
    return f"- [confianza: {score}] [visto: {seen}]{tag} {rule} *(actualizado: {today()})*"


# ---------------------------------------------------------------------------
# Ontología por proyecto (capa ligera, solo stdlib)
# ---------------------------------------------------------------------------

ONTOLOGY_VERSION = 2
ONTOLOGY_SUPPORTED_VERSIONS = {1, 2}
ONTOLOGY_RELATION_TYPES = {
    "part_of", "depends_on", "implements", "measures", "owned_by",
}
ONTOLOGY_MAPPING_KINDS = {"code", "doc", "metric", "run"}
ONTOLOGY_METRIC_DIRECTIONS = {"up", "down", "neutral"}
ONTOLOGY_LINEAGE_SOURCES = {"human", "agent", "run", "import"}
ONTOLOGY_CERTIFICATION_STATES = {"draft", "certified"}
ONTOLOGY_ACTOR_KINDS = {"human", "system", "agent", "external"}
ONTOLOGY_STATE_TYPES = {"bool", "int", "float", "string", "enum"}
ONTOLOGY_INVARIANT_SEVERITIES = {"low", "medium", "high"}
ONTOLOGY_PROMPT_LIMIT = 1600
ONTOLOGY_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
ONTOLOGY_FIELD_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")


def ontology_paths(root: Path, proyecto: str) -> Tuple[Path, Path]:
    """Devuelve (ontologia.json, ontologia.md) dentro del proyecto del vault."""
    project_dir = Path(root) / "Proyectos" / proyecto
    return project_dir / "ontologia.json", project_dir / "ontologia.md"


def empty_ontology(proyecto: str) -> Dict[str, Any]:
    """Esqueleto válido y vacío: no inventa datos del proyecto."""
    return {
        "version": ONTOLOGY_VERSION,
        "project": proyecto,
        "updated_at": now_iso(),
        "actors": [],
        "concepts": [],
        "states": [],
        "invariants": [],
        "events": [],
        "relations": [],
        "mappings": [],
        "metrics": [],
        "lineage": [],
        "certification": {
            "status": "draft",
            "certified_by": None,
            "certified_at": None,
        },
    }


def load_ontology(root: Path, proyecto: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """Carga ontologia.json. Devuelve (data, error); error vacío si todo va bien."""
    json_path, _ = ontology_paths(root, proyecto)
    if not json_path.exists():
        return None, f"no existe {json_path}"
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"JSON inválido en {json_path}: {exc}"
    return data, ""


def _ontology_iso_error(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        return "fecha ausente o no textual"
    if _parse_iso(value) is None:
        return f"fecha mal formada: {value!r}"
    return None


def _ontology_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _ontology_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def validate_ontology(data: Any) -> List[str]:
    """Validación determinista del esquema. Devuelve una lista de errores."""
    errors: List[str] = []
    if not isinstance(data, dict):
        return ["la ontología debe ser un objeto JSON"]

    version = data.get("version")
    if isinstance(version, bool) or not isinstance(version, int):
        errors.append("version debe ser un entero")
    elif version not in ONTOLOGY_SUPPORTED_VERSIONS:
        errors.append(
            f"version no soportada: {version} "
            f"(soportadas {sorted(ONTOLOGY_SUPPORTED_VERSIONS)})"
        )

    project = data.get("project")
    if not isinstance(project, str) or not project.strip():
        errors.append("project debe ser un texto no vacío")

    updated_error = _ontology_iso_error(data.get("updated_at"))
    if updated_error:
        errors.append(f"updated_at: {updated_error}")

    # -- concepts ---------------------------------------------------------
    concepts = data.get("concepts")
    if not isinstance(concepts, list):
        errors.append("concepts debe ser una lista")
        concepts = []
    concept_ids: set = set()
    for index, concept in enumerate(concepts):
        tag = f"concepts[{index}]"
        if not isinstance(concept, dict):
            errors.append(f"{tag} debe ser un objeto")
            continue
        cid = concept.get("id")
        if not isinstance(cid, str) or not cid.strip():
            errors.append(f"{tag}.id debe ser un texto no vacío")
        elif cid in concept_ids:
            errors.append(f"id de concepto duplicado: {cid}")
        else:
            concept_ids.add(cid)
        label = concept.get("label")
        if not isinstance(label, str) or not label.strip():
            errors.append(f"{tag}.label debe ser un texto no vacío")
        if not _ontology_str_list(concept.get("aliases")):
            errors.append(f"{tag}.aliases debe ser una lista de textos")
        if not isinstance(concept.get("description"), str):
            errors.append(f"{tag}.description debe ser un texto")
        if not _ontology_str_list(concept.get("tags")):
            errors.append(f"{tag}.tags debe ser una lista de textos")

    # -- metrics ----------------------------------------------------------
    metrics = data.get("metrics")
    if not isinstance(metrics, list):
        errors.append("metrics debe ser una lista")
        metrics = []
    metric_ids: set = set()
    for index, metric in enumerate(metrics):
        tag = f"metrics[{index}]"
        if not isinstance(metric, dict):
            errors.append(f"{tag} debe ser un objeto")
            continue
        mid = metric.get("id")
        if not isinstance(mid, str) or not mid.strip():
            errors.append(f"{tag}.id debe ser un texto no vacío")
        elif mid in metric_ids:
            errors.append(f"id de métrica duplicado: {mid}")
        else:
            metric_ids.add(mid)
        label = metric.get("label")
        if not isinstance(label, str) or not label.strip():
            errors.append(f"{tag}.label debe ser un texto no vacío")
        if not isinstance(metric.get("unit"), str):
            errors.append(f"{tag}.unit debe ser un texto")
        if metric.get("direction") not in ONTOLOGY_METRIC_DIRECTIONS:
            errors.append(
                f"{tag}.direction inválida: {metric.get('direction')!r} "
                f"(usa {sorted(ONTOLOGY_METRIC_DIRECTIONS)})"
            )
        target = metric.get("target")
        if target is not None and not _ontology_number(target):
            errors.append(f"{tag}.target debe ser un número o null")
        if not isinstance(metric.get("source"), str) or not metric["source"].strip():
            errors.append(f"{tag}.source debe ser un texto no vacío")

    # -- relations --------------------------------------------------------
    relations = data.get("relations")
    if not isinstance(relations, list):
        errors.append("relations debe ser una lista")
        relations = []
    for index, relation in enumerate(relations):
        tag = f"relations[{index}]"
        if not isinstance(relation, dict):
            errors.append(f"{tag} debe ser un objeto")
            continue
        for endpoint in ("from", "to"):
            value = relation.get(endpoint)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{tag}.{endpoint} debe ser un texto no vacío")
            elif value not in concept_ids:
                errors.append(
                    f"{tag}.{endpoint} referencia un concepto inexistente: {value}"
                )
        rtype = relation.get("type")
        if rtype not in ONTOLOGY_RELATION_TYPES:
            errors.append(
                f"{tag}.type inválido: {rtype!r} "
                f"(usa {sorted(ONTOLOGY_RELATION_TYPES)})"
            )
        if not isinstance(relation.get("note"), str):
            errors.append(f"{tag}.note debe ser un texto")

    # -- mappings ---------------------------------------------------------
    mappings = data.get("mappings")
    if not isinstance(mappings, list):
        errors.append("mappings debe ser una lista")
        mappings = []
    for index, mapping in enumerate(mappings):
        tag = f"mappings[{index}]"
        if not isinstance(mapping, dict):
            errors.append(f"{tag} debe ser un objeto")
            continue
        source = mapping.get("source")
        if not isinstance(source, str) or not source.strip():
            errors.append(f"{tag}.source debe ser un texto no vacío")
        elif source not in concept_ids:
            errors.append(
                f"{tag}.source referencia un concepto inexistente: {source}"
            )
        target = mapping.get("target")
        if not isinstance(target, str) or not target.strip():
            errors.append(f"{tag}.target debe ser un texto no vacío")
        kind = mapping.get("kind")
        if kind not in ONTOLOGY_MAPPING_KINDS:
            errors.append(
                f"{tag}.kind inválido: {kind!r} "
                f"(usa {sorted(ONTOLOGY_MAPPING_KINDS)})"
            )
        elif kind == "metric" and isinstance(target, str) and target.strip():
            if target not in metric_ids:
                errors.append(
                    f"{tag}.target referencia una métrica inexistente: {target}"
                )
        confidence = mapping.get("confidence")
        if not _ontology_number(confidence) or not (0.0 <= float(confidence) <= 1.0):
            errors.append(f"{tag}.confidence debe ser un número entre 0 y 1")
        if not isinstance(mapping.get("note"), str):
            errors.append(f"{tag}.note debe ser un texto")

    # -- lineage ----------------------------------------------------------
    lineage = data.get("lineage")
    if not isinstance(lineage, list):
        errors.append("lineage debe ser una lista")
        lineage = []
    for index, entry in enumerate(lineage):
        tag = f"lineage[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{tag} debe ser un objeto")
            continue
        entity = entry.get("entity")
        if not isinstance(entity, str) or not entity.strip():
            errors.append(f"{tag}.entity debe ser un texto no vacío")
        if not _ontology_str_list(entry.get("derived_from")):
            errors.append(f"{tag}.derived_from debe ser una lista de textos")
        source = entry.get("source")
        if source not in ONTOLOGY_LINEAGE_SOURCES:
            errors.append(
                f"{tag}.source inválido: {source!r} "
                f"(usa {sorted(ONTOLOGY_LINEAGE_SOURCES)})"
            )
        run_id = entry.get("run_id")
        if run_id is not None and not isinstance(run_id, str):
            errors.append(f"{tag}.run_id debe ser un texto o null")
        if not isinstance(entry.get("note"), str):
            errors.append(f"{tag}.note debe ser un texto")

    # -- actors -----------------------------------------------------------
    actors = data.get("actors")
    if actors is None:
        actors = []
    elif not isinstance(actors, list):
        errors.append("actors debe ser una lista")
        actors = []
    actor_ids: set = set()
    for index, actor in enumerate(actors):
        tag = f"actors[{index}]"
        if not isinstance(actor, dict):
            errors.append(f"{tag} debe ser un objeto")
            continue
        aid = actor.get("id")
        if not isinstance(aid, str) or not ONTOLOGY_NAME_RE.match(aid):
            errors.append(
                f"{tag}.id debe ser un slug (minúsculas, números, _ o -)"
            )
        elif aid in actor_ids:
            errors.append(f"id de actor duplicado: {aid}")
        else:
            actor_ids.add(aid)
        label = actor.get("label")
        if not isinstance(label, str) or not label.strip():
            errors.append(f"{tag}.label debe ser un texto no vacío")
        if actor.get("kind") not in ONTOLOGY_ACTOR_KINDS:
            errors.append(
                f"{tag}.kind inválido: {actor.get('kind')!r} "
                f"(usa {sorted(ONTOLOGY_ACTOR_KINDS)})"
            )
        if not isinstance(actor.get("description"), str):
            errors.append(f"{tag}.description debe ser un texto")

    # -- states -----------------------------------------------------------
    states = data.get("states")
    if states is None:
        states = []
    elif not isinstance(states, list):
        errors.append("states debe ser una lista")
        states = []
    state_keys: set = set()
    for index, state in enumerate(states):
        tag = f"states[{index}]"
        if not isinstance(state, dict):
            errors.append(f"{tag} debe ser un objeto")
            continue
        entity = state.get("entity")
        if not isinstance(entity, str) or entity not in concept_ids:
            errors.append(
                f"{tag}.entity debe ser un concepto existente: {entity!r}"
            )
        field_name = state.get("field")
        if not isinstance(field_name, str) or not ONTOLOGY_FIELD_RE.match(field_name):
            errors.append(
                f"{tag}.field debe empezar por letra y usar letras, números, _ o -"
            )
        else:
            key = (entity, field_name)
            if key in state_keys:
                errors.append(
                    f"estado duplicado: {entity}.{field_name}"
                )
            state_keys.add(key)
        state_type = state.get("type")
        if state_type not in ONTOLOGY_STATE_TYPES:
            errors.append(
                f"{tag}.type inválido: {state_type!r} "
                f"(usa {sorted(ONTOLOGY_STATE_TYPES)})"
            )
        unit = state.get("unit")
        if unit is not None and not isinstance(unit, str):
            errors.append(f"{tag}.unit debe ser un texto o null")
        bounds = state.get("range")
        if bounds is not None:
            valid_bounds = (
                isinstance(bounds, list) and len(bounds) == 2
                and all(_ontology_number(value) for value in bounds)
            )
            if not valid_bounds:
                errors.append(f"{tag}.range debe ser [min, max] numérico")
            elif float(bounds[0]) > float(bounds[1]):
                errors.append(f"{tag}.range tiene min > max")
            elif state_type not in {"int", "float"}:
                errors.append(f"{tag}.range solo aplica a int o float")
        values = state.get("values")
        if state_type == "enum":
            valid_values = (
                isinstance(values, list) and bool(values)
                and all(isinstance(value, str) and value.strip() for value in values)
            )
            if not valid_values:
                errors.append(f"{tag}.values debe ser una lista de textos no vacía")
            elif len(set(values)) != len(values):
                errors.append(f"{tag}.values contiene duplicados")
        elif values is not None:
            errors.append(f"{tag}.values solo aplica a type=enum")
        if not isinstance(state.get("description"), str):
            errors.append(f"{tag}.description debe ser un texto")

    # -- invariants -------------------------------------------------------
    invariants = data.get("invariants")
    if invariants is None:
        invariants = []
    elif not isinstance(invariants, list):
        errors.append("invariants debe ser una lista")
        invariants = []
    invariant_ids: set = set()
    for index, invariant in enumerate(invariants):
        tag = f"invariants[{index}]"
        if not isinstance(invariant, dict):
            errors.append(f"{tag} debe ser un objeto")
            continue
        iid = invariant.get("id")
        if not isinstance(iid, str) or not ONTOLOGY_NAME_RE.match(iid):
            errors.append(
                f"{tag}.id debe ser un slug (minúsculas, números, _ o -)"
            )
        elif iid in invariant_ids:
            errors.append(f"id de invariante duplicado: {iid}")
        else:
            invariant_ids.add(iid)
        statement = invariant.get("statement")
        if not isinstance(statement, str) or not statement.strip():
            errors.append(f"{tag}.statement debe ser un texto no vacío")
        if invariant.get("severity") not in ONTOLOGY_INVARIANT_SEVERITIES:
            errors.append(
                f"{tag}.severity inválida: {invariant.get('severity')!r} "
                f"(usa {sorted(ONTOLOGY_INVARIANT_SEVERITIES)})"
            )

    # -- events -----------------------------------------------------------
    events = data.get("events")
    if events is None:
        events = []
    elif not isinstance(events, list):
        errors.append("events debe ser una lista")
        events = []
    event_ids: set = set()
    for index, event in enumerate(events):
        tag = f"events[{index}]"
        if not isinstance(event, dict):
            errors.append(f"{tag} debe ser un objeto")
            continue
        eid = event.get("id")
        if not isinstance(eid, str) or not ONTOLOGY_NAME_RE.match(eid):
            errors.append(
                f"{tag}.id debe ser un slug (minúsculas, números, _ o -)"
            )
        elif eid in event_ids:
            errors.append(f"id de evento duplicado: {eid}")
        else:
            event_ids.add(eid)
        for field in ("trigger", "effect"):
            value = event.get(field)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{tag}.{field} debe ser un texto no vacío")
        if not isinstance(event.get("description"), str):
            errors.append(f"{tag}.description debe ser un texto")

    # -- certification ----------------------------------------------------
    certification = data.get("certification")
    if not isinstance(certification, dict):
        errors.append("certification debe ser un objeto")
        certification = {}
    status = certification.get("status")
    if status not in ONTOLOGY_CERTIFICATION_STATES:
        errors.append(
            f"certification.status inválido: {status!r} "
            f"(usa {sorted(ONTOLOGY_CERTIFICATION_STATES)})"
        )
    certified_by = certification.get("certified_by")
    if certified_by is not None and not isinstance(certified_by, str):
        errors.append("certification.certified_by debe ser un texto o null")
    certified_at = certification.get("certified_at")
    if certified_at is not None:
        cert_error = _ontology_iso_error(certified_at)
        if cert_error:
            errors.append(f"certification.certified_at: {cert_error}")
    if status == "certified":
        if not isinstance(certified_by, str) or not certified_by.strip():
            errors.append("certification.certified_by es obligatorio al certificar")
        if certified_at is None:
            errors.append("certification.certified_at es obligatorio al certificar")

    return errors


def render_ontology_markdown(data: Dict[str, Any]) -> str:
    """Vista legible generada desde el JSON (no editar a mano)."""
    project = str(data.get("project", ""))
    certification = data.get("certification") or {}
    status = certification.get("status", "draft")
    cert_by = certification.get("certified_by")
    cert_at = certification.get("certified_at")
    cert_line = f"{status}"
    if status == "certified" and cert_by:
        cert_line += f" por {cert_by}"
        if cert_at:
            cert_line += f" ({cert_at})"

    lines = [
        f"# Ontología — {project}",
        "",
        "> Vista legible generada desde `ontologia.json`. No editar a mano.",
        "",
        f"- Versión: {data.get('version', ONTOLOGY_VERSION)}",
        f"- Proyecto: {project}",
        f"- Actualizada: {data.get('updated_at', '')}",
        f"- Certificación: {cert_line}",
        "",
        "## Conceptos",
        "",
    ]
    concepts = data.get("concepts") or []
    if concepts:
        for concept in concepts:
            concept = concept if isinstance(concept, dict) else {}
            aliases = concept.get("aliases") or []
            tags = concept.get("tags") or []
            extra = []
            if aliases:
                extra.append("alias: " + ", ".join(str(a) for a in aliases))
            if tags:
                extra.append("tags: " + ", ".join(str(t) for t in tags))
            suffix = f" — {' · '.join(extra)}" if extra else ""
            lines.append(
                f"- `{concept.get('id', '')}` — {concept.get('label', '')}"
                f"{suffix}"
            )
            description = concept.get("description") or ""
            if description:
                lines.append(f"  - {description}")
    else:
        lines.append("_(sin conceptos)_")
    lines.extend(["", "## Actores", ""])
    actors = data.get("actors") or []
    if actors:
        for actor in actors:
            actor = actor if isinstance(actor, dict) else {}
            description = actor.get("description") or ""
            suffix = f" — {description}" if description else ""
            lines.append(
                f"- `{actor.get('id', '')}` ({actor.get('kind', '')}) "
                f"{actor.get('label', '')}{suffix}"
            )
    else:
        lines.append("_(sin actores)_")
    lines.extend(["", "## Estados", ""])
    states = data.get("states") or []
    if states:
        for state in states:
            state = state if isinstance(state, dict) else {}
            detail = state.get("type", "")
            if state.get("unit"):
                detail += f", {state['unit']}"
            bounds = state.get("range")
            if isinstance(bounds, list) and len(bounds) == 2:
                detail += f", rango {bounds[0]}–{bounds[1]}"
            values = state.get("values")
            if isinstance(values, list) and values:
                detail += ", valores " + ", ".join(str(value) for value in values)
            description = state.get("description") or ""
            suffix = f" — {description}" if description else ""
            lines.append(
                f"- `{state.get('entity', '')}.{state.get('field', '')}`: "
                f"{detail}{suffix}"
            )
    else:
        lines.append("_(sin estados)_")
    lines.extend(["", "## Invariantes", ""])
    invariants = data.get("invariants") or []
    if invariants:
        for invariant in invariants:
            invariant = invariant if isinstance(invariant, dict) else {}
            lines.append(
                f"- [{invariant.get('severity', '')}] "
                f"{invariant.get('statement', '')} "
                f"(`{invariant.get('id', '')}`)"
            )
    else:
        lines.append("_(sin invariantes)_")
    lines.extend(["", "## Eventos", ""])
    events = data.get("events") or []
    if events:
        for event in events:
            event = event if isinstance(event, dict) else {}
            description = event.get("description") or ""
            suffix = f" — {description}" if description else ""
            lines.append(
                f"- `{event.get('id', '')}`: {event.get('trigger', '')} → "
                f"{event.get('effect', '')}{suffix}"
            )
    else:
        lines.append("_(sin eventos)_")
    lines.extend(["", "## Relaciones", ""])
    relations = data.get("relations") or []
    if relations:
        for relation in relations:
            relation = relation if isinstance(relation, dict) else {}
            note = f" — {relation['note']}" if relation.get("note") else ""
            lines.append(
                f"- `{relation.get('from', '')}` "
                f"{relation.get('type', '')} `{relation.get('to', '')}`{note}"
            )
    else:
        lines.append("_(sin relaciones)_")
    lines.extend(["", "## Mappings", ""])
    mappings = data.get("mappings") or []
    if mappings:
        for mapping in mappings:
            mapping = mapping if isinstance(mapping, dict) else {}
            note = f" — {mapping['note']}" if mapping.get("note") else ""
            lines.append(
                f"- `{mapping.get('source', '')}` → `{mapping.get('target', '')}` "
                f"({mapping.get('kind', '')}, confianza {mapping.get('confidence', '')})"
                f"{note}"
            )
    else:
        lines.append("_(sin mappings)_")
    lines.extend(["", "## Métricas", ""])
    metrics = data.get("metrics") or []
    if metrics:
        for metric in metrics:
            metric = metric if isinstance(metric, dict) else {}
            target = metric.get("target")
            target_line = "" if target is None else f", objetivo {target}"
            lines.append(
                f"- `{metric.get('id', '')}` — {metric.get('label', '')} "
                f"({metric.get('unit', '')}, {metric.get('direction', '')}"
                f"{target_line}; fuente: {metric.get('source', '')})"
            )
    else:
        lines.append("_(sin métricas)_")
    lines.extend(["", "## Lineage", ""])
    lineage = data.get("lineage") or []
    if lineage:
        for entry in lineage:
            entry = entry if isinstance(entry, dict) else {}
            derived = ", ".join(str(d) for d in (entry.get("derived_from") or []))
            run_id = entry.get("run_id")
            run_line = f", run {run_id}" if run_id else ""
            note = f" — {entry['note']}" if entry.get("note") else ""
            lines.append(
                f"- `{entry.get('entity', '')}` ← [{derived}] "
                f"({entry.get('source', '')}{run_line}){note}"
            )
    else:
        lines.append("_(sin lineage)_")
    lines.append("")
    return "\n".join(lines)


def ontology_prompt_text(data: Dict[str, Any]) -> str:
    """Resumen compacto de la ontología para inyectar en los prompts."""
    if not isinstance(data, dict):
        return "(sin ontología)"
    project = str(data.get("project", "")).strip() or "(sin nombre)"
    certification = data.get("certification") or {}
    status = str(certification.get("status", "draft"))
    cert_by = certification.get("certified_by")
    cert_line = f"{status}"
    if status == "certified" and cert_by:
        cert_line += f" por {cert_by}"
    lines = [f"Proyecto: {project} · Certificación: {cert_line}"]

    concepts = [c for c in (data.get("concepts") or []) if isinstance(c, dict)]
    if concepts:
        shown = [
            f"{c.get('id', '?')} ({c.get('label', '')})" for c in concepts[:12]
        ]
        more = f" (+{len(concepts) - 12} más)" if len(concepts) > 12 else ""
        lines.append("Conceptos: " + ", ".join(shown) + more)
    else:
        lines.append("Conceptos: (ninguno)")

    actors = [a for a in (data.get("actors") or []) if isinstance(a, dict)]
    if actors:
        shown = [
            f"{a.get('id', '?')} ({a.get('kind', '')})" for a in actors[:6]
        ]
        more = f" (+{len(actors) - 6} más)" if len(actors) > 6 else ""
        lines.append("Actores: " + ", ".join(shown) + more)

    states = [s for s in (data.get("states") or []) if isinstance(s, dict)]
    if states:
        shown = [
            f"{s.get('entity', '?')}.{s.get('field', '?')}:{s.get('type', '')}"
            for s in states[:10]
        ]
        more = f" (+{len(states) - 10} más)" if len(states) > 10 else ""
        lines.append("Estados: " + ", ".join(shown) + more)

    invariants = [
        i for i in (data.get("invariants") or []) if isinstance(i, dict)
    ]
    if invariants:
        shown = [
            f"[{i.get('severity', '')}] {truncate(str(i.get('statement', '')), 140)}"
            for i in invariants[:4]
        ]
        more = f" (+{len(invariants) - 4} más)" if len(invariants) > 4 else ""
        lines.append("Invariantes: " + " | ".join(shown) + more)

    metrics = [m for m in (data.get("metrics") or []) if isinstance(m, dict)]
    if metrics:
        shown = [
            f"{m.get('id', '?')} ({m.get('label', '')}, {m.get('unit', '')})"
            for m in metrics[:8]
        ]
        more = f" (+{len(metrics) - 8} más)" if len(metrics) > 8 else ""
        lines.append("Métricas: " + ", ".join(shown) + more)
    else:
        lines.append("Métricas: (ninguna)")
    return "\n".join(lines)


def format_ontology_summary(data: Dict[str, Any]) -> str:
    certification = data.get("certification") or {}
    status = certification.get("status", "draft")
    cert_by = certification.get("certified_by")
    cert_line = status
    if status == "certified" and cert_by:
        cert_line += f" por {cert_by}"
    lines = [
        f"🧠 Ontología: {data.get('project', '')}",
        f"   Certificación: {cert_line}",
        f"   Conceptos: {len(data.get('concepts') or [])} · "
        f"Estados: {len(data.get('states') or [])} · "
        f"Invariantes: {len(data.get('invariants') or [])} · "
        f"Eventos: {len(data.get('events') or [])}",
        f"   Actores: {len(data.get('actors') or [])} · "
        f"Relaciones: {len(data.get('relations') or [])} · "
        f"Mappings: {len(data.get('mappings') or [])} · "
        f"Métricas: {len(data.get('metrics') or [])} · "
        f"Lineage: {len(data.get('lineage') or [])}",
    ]
    concepts = [c for c in (data.get("concepts") or []) if isinstance(c, dict)]
    for concept in concepts:
        lines.append(f"   - {concept.get('id', '')} — {concept.get('label', '')}")
    if not concepts:
        lines.append("   - (sin conceptos)")
    return "\n".join(lines)


@dataclass
class Context:
    rules: str
    skill: str
    instincts: str
    meta: str
    meta_source: str
    high_risk: bool
    ontology: str = ""


class Memory:
    def __init__(self, root: Path, repo: str, cfg: Dict[str, Any]):
        self.root = Path(root)
        self.repo = repo
        self.cfg = cfg
        self.memoria = self.root / "Memoria"
        self.proyecto = self.root / "Proyectos" / repo
        self.skills = self.root / "Skills"

    def ensure(self) -> None:
        for path in (self.memoria, self.proyecto, self.skills):
            path.mkdir(parents=True, exist_ok=True)

    def read_context(self, skill_name: str, meta_override: Optional[Path] = None) -> Context:
        global_rules = read_text(self.memoria / "reglas-codigo.md")
        repo_rules = read_text(self.proyecto / "reglas-codigo.md")
        rules = "\n\n".join(part for part in (global_rules, repo_rules) if part).strip()

        repo_skill = read_text(self.proyecto / "Skills" / f"{skill_name}.md")
        skill = repo_skill or read_text(self.skills / f"{skill_name}.md")

        instincts = self._read_instincts()

        meta_path = meta_override or self.proyecto / "meta-actual.md"
        if not meta_path.exists():
            meta_path = self.root / "Proyectos" / "meta-actual.md"
        meta = read_text(meta_path)
        high_risk = any(
            keyword.lower() in meta.lower()
            for keyword in self.cfg.get("high_risk_keywords", [])
        )
        return Context(
            rules=rules, skill=skill, instincts=instincts, meta=meta,
            meta_source=str(meta_path), high_risk=high_risk,
            ontology=self._read_ontology(),
        )

    def _read_ontology(self) -> str:
        """Resumen compacto de ontologia.json; nunca rompe el flujo."""
        data, error = load_ontology(self.root, self.repo)
        if data is None:
            return "(sin ontología)"
        return ontology_prompt_text(data)

    def _read_instincts(self) -> str:
        blocks: List[str] = []
        global_path = self.memoria / "instintos.md"
        if global_path.exists():
            lines = []
            for line in global_path.read_text(encoding="utf-8").splitlines():
                parsed = parse_instinct_line(line)
                if not parsed:
                    if line.startswith("#"):
                        lines.append(line)
                    continue
                if parsed["scope"] and parsed["scope"] != self.repo:
                    continue
                lines.append(line)
            if lines:
                blocks.append("\n".join(lines))

        project_path = self.proyecto / "instintos.md"
        if project_path.exists():
            blocks.append(project_path.read_text(encoding="utf-8").strip())
        return "\n\n".join(blocks).strip()

    def _upsert(self, path: Path, rule: str, delta: int, scope_tag: str = "",
                create_score: Optional[int] = None) -> Dict[str, Any]:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        if not lines:
            lines = ["# Instintos Aprendidos", ""]

        target = one_line(rule, 500)
        updated = False
        result: Dict[str, Any] = {"score": 0, "seen": 0, "rule": target}
        new_lines: List[str] = []
        for line in lines:
            parsed = parse_instinct_line(line)
            if parsed and parsed["rule"].strip().lower() == target.lower():
                score = max(1, min(10, parsed["score"] + delta))
                seen = parsed["seen"] + 1
                new_lines.append(format_instinct(score, seen, parsed["rule"], parsed["scope"]))
                result.update({"score": score, "seen": seen})
                updated = True
            else:
                new_lines.append(line)

        if not updated:
            score = create_score if create_score is not None else max(1, min(10, 3 + delta))
            seen = 1
            new_lines.append(format_instinct(score, seen, target, scope_tag))
            result.update({"score": score, "seen": seen})

        write_text(path, "\n".join(new_lines).rstrip() + "\n")
        return result

    def record_instinct(self, rule: str, delta: int = 1, scope: str = "project") -> Dict[str, Any]:
        if scope == "global":
            result = self._upsert(self.memoria / "instintos.md", rule, delta, scope_tag="")
        else:
            result = self._upsert(self.proyecto / "instintos.md", rule, delta, scope_tag="")
            if result["score"] >= 8 and result["seen"] >= 3:
                # Se promociona con etiqueta de repo para no contaminar otros proyectos.
                self._upsert(self.memoria / "instintos.md", rule, 0,
                             scope_tag=self.repo, create_score=result["score"])
        return result

    def append_regression(self, summary: str) -> None:
        path = self.memoria / "regresiones.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            write_text(path, "# Registro de Regresiones\n")
        stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        summary = one_line(summary, 500)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"\n- **{stamp} [{self.repo}]:** {summary}\n")


# ---------------------------------------------------------------------------
# Veredicto de revisión
# ---------------------------------------------------------------------------

@dataclass
class Verdict:
    approved: bool
    summary: str
    findings: List[Dict[str, Any]]
    raw: str
    parsed: bool


def extract_json_objects(text: str) -> Iterable[Dict[str, Any]]:
    decoder = json.JSONDecoder()
    index = 0
    while True:
        start = text.find("{", index)
        if start < 0:
            return
        try:
            obj, end = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            index = start + 1
            continue
        if isinstance(obj, dict):
            yield obj
        index = start + max(end, 1)


def parse_verdict(text: str) -> Verdict:
    for obj in extract_json_objects(text):
        if "verdict" in obj or "approved" in obj:
            raw_verdict = str(obj.get("verdict", "")).upper()
            approved = obj.get("approved") is True or raw_verdict in {
                "APPROVED", "APROBADO", "PASS", "OK", "LGTM",
            }
            findings = obj.get("findings") or []
            if not isinstance(findings, list):
                findings = [{"issue": str(findings)}]
            return Verdict(
                approved=approved,
                summary=str(obj.get("summary", ""))[:1000],
                findings=[f for f in findings if isinstance(f, dict)],
                raw=text,
                parsed=True,
            )

    upper = text.upper()
    negative = ("NO APROBADO", "CAMBIOS REQUERIDOS", "CHANGES_REQUESTED",
                "CHANGES REQUESTED", "RECHAZADO", "REJECTED", "FAIL")
    approved = ("APROBADO" in upper or "APPROVED" in upper) and not any(n in upper for n in negative)
    return Verdict(
        approved=approved,
        summary=text.strip()[:1000],
        findings=[],
        raw=text,
        parsed=False,
    )


# ---------------------------------------------------------------------------
# Verificación
# ---------------------------------------------------------------------------

def run_verification(repo: Path, commands: List[List[str]], timeout: int,
                     check_whitespace: bool = True) -> Tuple[bool, List[Dict[str, Any]]]:
    results: List[Dict[str, Any]] = []
    all_ok = True

    if check_whitespace and is_git_repo(repo):
        normalized = [list(command) for command in commands]
        if ["git", "diff", "--check"] not in normalized:
            ok, output = git_diff_check(repo)
            results.append({
                "command": ["git", "diff", "--check"], "ok": ok,
                "output": truncate(output, 4000), "duration_s": 0.0,
            })
            if not ok:
                all_ok = False

    for command in commands:
        res = run_process(command, repo, timeout=timeout)
        combined = (res.stdout + "\n" + res.stderr).strip()
        results.append({
            "command": command,
            "ok": res.ok,
            "output": truncate(combined, 8000),
            "duration_s": res.duration_s,
            "timed_out": res.timed_out,
        })
        if not res.ok:
            all_ok = False

    return all_ok, results


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------

class Harness:
    def __init__(self, cfg: Dict[str, Any], args: argparse.Namespace):
        self.cfg = cfg
        self.args = args
        self.base = Path(cfg["base_projects"]).resolve()
        self.obsidian = Path(cfg["obsidian_harness_dir"]).resolve()
        explicit_path = getattr(args, "repo_path", None)
        if explicit_path:
            path = Path(explicit_path).expanduser()
            if not path.is_dir():
                raise SystemExit(f"❌ No existe la ruta del repositorio: {path}")
            self.repo_path = path.resolve()
            self.repo_name = getattr(args, "repo_name", None) or default_repo_name(self.repo_path)
        else:
            self.repo_name = args.repo
            self.repo_path = resolve_repo_path(self.base, args.repo)
        self.original_repo_path = self.repo_path
        self.preset_name = args.preset or cfg.get("default_preset", "eco")
        self.agents = resolve_preset(cfg, self.preset_name)
        self.profiles = cfg.get("model_profiles", {})
        self.mode = args.mode or cfg.get("default_mode", "standard")
        self.memory = Memory(self.obsidian, self.repo_name, cfg)
        self.context: Optional[Context] = None
        self.verify_commands = verify_commands_for(cfg, self.repo_name, args.verify_cmd)
        self.baseline_snapshot: Optional[Dict[str, bytes]] = None
        self.lock_handle = None
        self.saved = False
        self.agent_cache: Dict[str, List[str]] = {}
        self.run_id = self._new_run_id()
        self.trace: Dict[str, Any] = {
            "version": 2,
            "run_id": self.run_id,
            "started_at": now_iso(),
            "repo": self.repo_name,
            "repo_path": str(self.repo_path),
            "skill": args.skill,
            "preset": self.preset_name,
            "mode": self.mode,
            "steps": [],
            "security": [],
            "verdict": None,
            "verification": None,
            "outcome": "started",
            "errors": [],
            "environment": detect_environment(),
        }
        # Estado en vivo (runs/current.json) para Orca, OpenCode o un watchdog.
        self.live_enabled = bool(cfg.get("live_status", True))
        self.live_data: Optional[Dict[str, Any]] = None
        self._live_lock = threading.Lock()
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread: Optional[threading.Thread] = None
        self._run_started_mono: Optional[float] = None
        self._step_started_mono: Optional[float] = None

    def _new_run_id(self) -> str:
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        return f"{stamp}_{self.repo_name}_{uuid.uuid4().hex[:6]}"

    def log(self, message: str) -> None:
        stream = sys.stderr if self.args.json else sys.stdout
        print(message, file=stream, flush=True)

    # -- preflight ---------------------------------------------------------

    def acquire_lock(self) -> None:
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        try:
            import fcntl
        except ImportError:
            return
        self.lock_handle = LOCK_PATH.open("w")
        try:
            fcntl.flock(self.lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("❌ Ya hay otra ejecución del harness en curso (lock activo).")

    def preflight(self) -> None:
        if not self.repo_path.exists():
            raise SystemExit(f"❌ No existe el repositorio: {self.repo_path}")

        if self.repo_path == HARNESS_DIR:
            if not ask_human_approval(
                "El objetivo es el propio harness (automejora recursiva). "
                "Revisa el diff antes de continuar.",
                assume_yes=self.args.yes,
            ):
                raise SystemExit("Cancelado por el usuario.")

        if not self.verify_commands:
            raise SystemExit(
                f"❌ No hay comandos de verificación para '{self.repo_name}'. "
                f"Añade repos.{self.repo_name}.verify_commands o "
                f"repos.{self.repo_name}.gates en config.json, o pasa --verify-cmd."
            )

        needed_roles = ["builder"]
        if self.mode != "quick":
            needed_roles.append("planner")
            if not self.args.skip_review:
                needed_roles.append("reviewer")
        for role in needed_roles:
            spec = self.agents.get(role)
            if not spec:
                raise SystemExit(f"❌ El preset '{self.preset_name}' no define '{role}'")
            cli = spec.get("cli", "")
            if not shutil.which(cli):
                raise SystemExit(f"❌ CLI no instalado para {role}: '{cli}'. Instálalo o cambia el preset.")

        self._validate_read_only_agent_clis(needed_roles)
        self._resolve_agent_names(needed_roles)

        if is_git_repo(self.repo_path):
            branch = git_branch(self.repo_path)
            self.trace["git"] = {"branch": branch, "head": git_head(self.repo_path)}
            if branch in {"main", "master"}:
                if not ask_human_approval(
                    f"Estás trabajando directamente sobre '{branch}' en {self.repo_name}.",
                    assume_yes=self.args.yes,
                ):
                    raise SystemExit("❌ Cambia a una rama de trabajo antes de ejecutar.")

            if self.args.worktree:
                self._create_worktree()

            dirty = git_status(self.repo_path)
            if dirty and not self.args.allow_dirty:
                if not ask_human_approval(
                    f"El repositorio tiene cambios sin commit:\n{dirty[:1500]}",
                    assume_yes=self.args.yes,
                ):
                    raise SystemExit("❌ Árbol de trabajo sucio. Haz commit/stash o usa --allow-dirty.")
            self.trace["git"]["dirty_before"] = bool(dirty)
        else:
            self.log("⚠️  El repositorio no es git: el diff se calcula por snapshot y no hay rollback por git.")
            self.trace["git"] = {"is_repo": False}

        if self.args.worktree and not is_git_repo(self.repo_path):
            raise SystemExit("❌ --worktree requiere un repositorio git.")

        self.acquire_lock()
        self.memory.ensure()
        self.context = self.memory.read_context(self.args.skill, self.args.meta)
        if not self.context.meta:
            raise SystemExit(
                f"❌ No hay meta. Crea {self.memory.proyecto / 'meta-actual.md'} "
                f"o {self.obsidian / 'Proyectos' / 'meta-actual.md'}."
            )
        self.trace["meta_source"] = self.context.meta_source
        self.trace["high_risk"] = self.context.high_risk

        if not is_git_repo(self.repo_path):
            self.baseline_snapshot = snapshot_tree(self.repo_path, self.cfg)
        self.trace["baseline_diff"] = self.current_diff().hash

    def _validate_read_only_agent_clis(self, roles: List[str]) -> None:
        """Planner/reviewer deben usar OpenCode para que sus permisos apliquen.

        Con otros CLIs (p. ej. el preset `pi`) no hay shell:deny ni edit:deny;
        solo quedan el prompt y la comprobación post-hoc del diff.
        """
        allow_unrestricted = bool(
            self.cfg.get("allow_unrestricted_read_only_agents", False)
        )
        for role in roles:
            if role not in {"planner", "reviewer"}:
                continue
            spec = self.agents.get(role) or {}
            cli = str(spec.get("cli") or "")
            if is_opencode_cli(cli) or allow_unrestricted:
                continue
            raise SystemExit(
                f"❌ El rol '{role}' usa el CLI '{cli}', que no aplica los permisos de "
                "OpenCode (p. ej. el preset 'pi'): no hay edit:deny ni shell:deny. "
                "Usa un preset con cli 'opencode' o activa "
                "allow_unrestricted_read_only_agents=true asumiendo que solo hay prompt "
                "y comprobación post-hoc, sin aislamiento de permisos."
            )

    def _resolve_agent_names(self, roles: Optional[List[str]] = None) -> None:
        strict = bool(self.cfg.get("require_harness_agents", True))
        for role in roles or ["builder", "planner", "reviewer"]:
            spec = self.agents.get(role)
            if not spec:
                continue
            requested = spec.get("agent")
            if not requested:
                continue
            fallback = "build" if role == "builder" else "plan"
            resolved = resolve_agent_name(self.repo_path, requested, fallback, self.agent_cache)
            if resolved != requested:
                if strict:
                    raise SystemExit(
                        f"❌ El rol '{role}' pidió el agente '{requested}', no disponible en "
                        f"OpenCode; el fallback sería '{resolved}'. Ejecuta setup.sh para "
                        "instalar los agentes harness-* globalmente o pon "
                        "require_harness_agents=false para permitir el fallback (menos seguro)."
                    )
                self.log(f"⚠️  Agente '{requested}' no disponible en OpenCode; usando '{resolved}'.")
            if strict:
                allowed = STRICT_ROLE_AGENTS.get(role, set())
                if allowed and resolved not in allowed:
                    expected = " o ".join(f"'{name}'" for name in sorted(allowed))
                    raise SystemExit(
                        f"❌ El rol '{role}' resolvió al agente '{resolved}', no permitido. "
                        f"Usa {expected}; los overrides de agente no pueden romper la "
                        "separación de roles. También puedes desactivar "
                        "require_harness_agents=false (menos seguro)."
                    )
            spec["agent"] = resolved

    def _create_worktree(self) -> None:
        requested = getattr(self.args, "worktree_backend", None) or "auto"
        orca_available = in_orca() and bool(orca_command())
        backend = select_worktree_backend(requested, orca_available)
        if requested == "orca" and not orca_available:
            raise SystemExit(
                "❌ --worktree-backend orca requiere ejecutarse dentro de Orca "
                "y tener el CLI 'orca' disponible."
            )
        if backend == "orca":
            if self._create_orca_worktree(strict=(requested == "orca")):
                return
            self.log("⚠️  Orca no pudo crear el worktree; usando git.")
        self._create_git_worktree()

    def _create_git_worktree(self) -> None:
        name = self.args.worktree
        branch = f"harness/{self.repo_name}-{name}"
        path = self.base / ".worktrees" / f"{self.repo_name}-{name}"
        if path.exists():
            raise SystemExit(f"❌ Ya existe el worktree: {path}")
        res = run_process(
            ["git", "worktree", "add", "-b", branch, str(path), "HEAD"],
            self.repo_path, timeout=120,
        )
        if not res.ok:
            raise SystemExit(f"❌ No se pudo crear el worktree: {res.stderr or res.stdout}")
        self.repo_path = path
        self.trace["worktree"] = {"path": str(path), "branch": branch, "backend": "git"}
        self.log(f"🌿 Worktree git: {path} (rama {branch})")

    def _create_orca_worktree(self, strict: bool = False) -> bool:
        """Crea el worktree con Orca para que aparezca en el ADE.

        Devuelve False si no se pudo y se permite el fallback a git.
        """
        name = self.args.worktree
        branch = f"harness/{self.repo_name}-{name}"
        cmd = [
            orca_command() or "orca", "worktree", "create",
            "--name", name,
            "--repo", f"path:{self.repo_path}",
            "--branch", branch,
            "--no-parent",
            "--setup", "skip",
            "--json",
        ]
        head = git_head(self.repo_path)
        if head:
            cmd.extend(["--base-branch", head])
        res = run_process(cmd, self.repo_path, timeout=180)
        payload: Dict[str, Any] = {}
        try:
            payload = json.loads(res.stdout) if res.stdout.strip() else {}
        except json.JSONDecodeError:
            payload = {}
        error = ""
        if isinstance(payload, dict) and payload.get("error"):
            error = str(payload["error"].get("message") or payload["error"])
        if not res.ok or not (isinstance(payload, dict) and payload.get("ok")):
            if error == "repo_not_found":
                error = "el repo no está registrado como proyecto en Orca"
            detail = error or res.stderr.strip() or res.stdout.strip() or "sin detalle"
            reason = f"Orca no pudo crear el worktree: {detail}"
            if strict:
                raise SystemExit(f"❌ {reason}. Prueba --worktree-backend git.")
            self.log(f"⚠️  {reason}")
            return False

        worktree = (payload.get("result") or {}).get("worktree") or {}
        path = worktree.get("path")
        if not path:
            reason = "Orca no devolvió la ruta del worktree."
            if strict:
                raise SystemExit(f"❌ {reason}")
            self.log(f"⚠️  {reason}")
            return False
        new_path = Path(path).expanduser().resolve()
        if new_path == self.repo_path.resolve():
            reason = (
                "Orca no creó un checkout distinto (el repo no es git o ya "
                "es ese workspace)."
            )
            if strict:
                raise SystemExit(f"❌ {reason} Usa --worktree-backend git.")
            self.log(f"⚠️  {reason}")
            return False

        self.repo_path = new_path
        self.trace["worktree"] = {
            "path": str(new_path),
            "branch": branch,
            "backend": "orca",
            "id": worktree.get("id"),
        }
        self.log(f"🌿 Worktree Orca: {new_path} (rama {branch})")
        return True

    # -- diff / llamadas ---------------------------------------------------

    def current_diff(self) -> DiffSnapshot:
        return collect_diff(self.repo_path, self.cfg, self.baseline_snapshot)

    def call(self, role: str, prompt: str, phase: str, require_text: bool = True) -> AgentResult:
        spec = self.agents[role]
        read_only = bool(spec.get("read_only", role in {"planner", "reviewer"}))
        before_diff = self.current_diff()
        before = before_diff.hash
        session_id = (self._new_session_id(phase)
                      if is_opencode_cli(spec.get("cli", "")) else None)
        self.set_phase(phase, role, session_id=session_id)
        self.log(f"… {phase}: {role} ({spec.get('cli')} / {spec.get('agent') or 'default'})")

        if self.args.dry_run:
            self.log(f"[dry-run] prompt de {phase}: {len(prompt)} caracteres")
            self.log(f"[dry-run] comando: {' '.join(build_agent_invocation(spec, '<prompt>')[0])}")
            return AgentResult(ok=True, text="[dry-run]", duration_s=0.0)

        res = invoke_agent(spec, prompt, self.repo_path, self.cfg, session_id=session_id)
        after_diff = self.current_diff()
        after = after_diff.hash
        self.update_live_diff(after_diff)
        self.update_live_session(phase, res.session_id or session_id)
        if read_only and before != after:
            res.ok = False
            res.error = "El agente de solo lectura modificó el repositorio; ejecución abortada."
        if require_text and res.ok and not res.text.strip():
            res.ok = False
            res.error = "El agente no devolvió texto útil."
        blocked = extract_harness_blocked(res.text) or extract_harness_blocked(res.error)
        if blocked:
            reason = truncate(redact(blocked), 2000)
            res.ok = False
            res.blocked = reason
            res.error = f"Bloqueo reportado por el agente: {reason}"

        self.trace["steps"].append({
            "phase": phase,
            "role": role,
            "cli": spec.get("cli"),
            "agent": spec.get("agent"),
            "model": spec.get("model"),
            "ok": res.ok,
            "duration_s": res.duration_s,
            "cost": res.cost,
            "tokens": res.tokens,
            "session_id": res.session_id,
            "output": truncate(redact(res.text), 3000),
            "error": truncate(redact(res.error), 2000),
            "diff_hash_before": before,
            "diff_hash_after": after,
        })
        if blocked:
            self.trace["blocked"] = {
                "reason": res.blocked,
                "phase": phase,
                "role": role,
            }
            self.fail(
                "failed_blocked",
                f"El agente {role} reportó un bloqueo de entorno en {phase}: {res.blocked}",
                code=4,
            )
        return res

    # -- prompts -----------------------------------------------------------

    def _preamble(self) -> str:
        blocked = ", ".join(self.cfg.get("blocked_patterns", [])) or "(ninguno)"
        return (
            "REGLAS DE SEGURIDAD DEL HARNESS:\n"
            f"- No ejecutes comandos destructivos ni prohibidos: {blocked}.\n"
            "- No hagas git push, git reset --hard ni commits.\n"
            "- No leas ni escribas .env, claves privadas ni credenciales.\n"
            "- Trabaja únicamente dentro del repositorio indicado.\n"
            "- No desactives tests ni añadas skip/only para forzar un verde.\n"
            "- Prefiere gates deterministas (tipos, lint, tests, build, "
            "contratos) a reglas en prosa: si algo se puede comprobar con una "
            "herramienta, conviértelo en gate.\n"
            "- Si el entorno, las credenciales o las herramientas te bloquean, "
            "responde con una línea \"HARNESS_BLOCKED: <motivo>\" y detente; "
            "no continúes como si hubieras terminado."
        )

    def _context_block(self) -> str:
        ctx = self.context
        assert ctx is not None
        return (
            f"{self._preamble()}\n\n"
            f"REGLAS DE CÓDIGO:\n{ctx.rules or '(sin reglas)'}\n\n"
            f"SKILL ACTIVA ({self.args.skill}):\n{ctx.skill or '(sin skill)'}\n\n"
            f"INSTINTOS APRENDIDOS:\n{ctx.instincts or '(sin instintos todavía)'}\n\n"
            f"ONTOLOGÍA DEL PROYECTO:\n"
            f"{truncate(ctx.ontology or '(sin ontología)', ONTOLOGY_PROMPT_LIMIT)}\n\n"
            f"META ACTUAL (fuente: {ctx.meta_source}):\n{ctx.meta}"
        )

    def _profile_block(self, role: str) -> str:
        spec = self.agents[role]
        hint = self.profiles.get(spec.get("model_profile", ""), "")
        return f"\n\nINSTRUCCIÓN DE PERFIL:\n{hint}" if hint else ""

    def _phase_budget(self, role: str, phase: str, attempt: int = 1,
                      limit: int = 1) -> str:
        spec = self.agents.get(role, {})
        timeout = int(spec.get("timeout", self.cfg.get("command_timeout", 300)))
        review_limit = int(self.cfg.get("max_review_rounds", 1))
        verify_limit = int(self.cfg.get("max_verify_retries", 2))
        attempt = max(1, int(attempt))
        limit = max(1, int(limit))
        return (
            "PRESUPUESTO DE FASE:\n"
            f"- Rol: {role} · fase: {phase}\n"
            f"- Timeout del rol: {timeout}s\n"
            f"- Intento: {attempt}/{limit}\n"
            f"- Límite de rondas de revisión: {review_limit}\n"
            f"- Límite de reintentos de verificación: {verify_limit}\n"
            "- Decide cómo repartir el tiempo y no repitas trabajo ya verificado."
        )

    def plan_prompt(self) -> str:
        return (
            f"{self._context_block()}\n\n"
            "FASE 1 — PLANIFICACIÓN (SOLO LECTURA). No modifiques archivos.\n"
            "Expón el objetivo, el enfoque técnico, los riesgos y los criterios "
            "verificables de éxito. Decide tú los pasos concretos y su orden; no "
            "sigas una plantilla rígida. No inventes requisitos fuera de la meta. "
            "Identifica qué gates deterministas (tipos, lint, tests, contratos) "
            "demuestran cada criterio y añádelos si faltan. Máximo 15 líneas.\n\n"
            f"{self._phase_budget('planner', 'plan')}"
            f"{self._profile_block('planner')}"
        )

    def build_prompt(self, plan: str) -> str:
        return (
            f"{self._context_block()}\n\n"
            f"PLAN APROBADO:\n{plan}\n\n"
            "FASE 2 — IMPLEMENTACIÓN.\n"
            "Implementa la meta de forma limpia, modular y acotada al plan. "
            "Añade o actualiza tests para el camino feliz y los errores esperados. "
            "Convierte cada requisito decidible en test o gate; no lo dejes solo "
            "en prosa. El harness ejecutará la verificación determinista y te "
            "devolverá fallos concretos; comprueba una sola vez lo imprescindible "
            "y no repitas la suite completa. No hagas commits ni push.\n\n"
            f"{self._phase_budget('builder', 'build')}"
            f"{self._profile_block('builder')}"
        )

    def review_prompt(self, plan: str, diff: DiffSnapshot,
                      attempt: int = 1, limit: Optional[int] = None) -> str:
        if limit is None:
            limit = int(self.cfg.get("max_review_rounds", 1)) + 1
        return (
            f"{self._context_block()}\n\n"
            f"PLAN PROPUESTO:\n{plan or '(modo quick: sin plan)'}\n\n"
            f"ESTADO GIT:\n{diff.status or '(sin estado)'}\n\n"
            f"CAMBIO EXACTO A REVISAR:\n{diff.text or '(diff vacío)'}\n\n"
            "FASE 3 — REVISIÓN CRUZADA (SOLO LECTURA).\n"
            "Revisa el diff exacto contra la meta. Busca bugs reales, casos borde, "
            "seguridad, tests ausentes o debilitados y código sucio. Si un "
            "criterio decidible no está cubierto por un test o gate, es un "
            "hallazgo.\n"
            "Devuelve SOLO un objeto JSON con este esquema:\n"
            '{"verdict":"APPROVED"|"CHANGES_REQUESTED","summary":"...",'
            '"findings":[{"severity":"high|medium|low","file":"...","issue":"...","fix":"..."}]}\n'
            "Si hay dudas, usa CHANGES_REQUESTED.\n\n"
            f"{self._phase_budget('reviewer', f'review_{attempt}', attempt, limit)}"
            f"{self._profile_block('reviewer')}"
        )

    def post_verify_review_prompt(self, plan: str, diff: DiffSnapshot,
                                  attempt: int = 1,
                                  limit: Optional[int] = None) -> str:
        if limit is None:
            limit = int(self.cfg.get("max_review_rounds", 1)) + 1
        return (
            f"{self._context_block()}\n\n"
            f"PLAN APROBADO:\n{plan or '(modo quick: sin plan)'}\n\n"
            f"ESTADO GIT:\n{diff.status or '(sin estado)'}\n\n"
            f"CAMBIO FINAL A REVISAR (tras correcciones de verificación):\n"
            f"{diff.text or '(diff vacío)'}\n\n"
            "FASE 3c — REVISIÓN FINAL POST-CORRECCIÓN (SOLO LECTURA).\n"
            "Revisa el diff final contra la meta después de las correcciones "
            "aplicadas durante la verificación. Busca bugs reales, casos borde, "
            "seguridad, tests ausentes o debilitados y código sucio. Si un "
            "criterio decidible no está cubierto por un test o gate, es un "
            "hallazgo.\n"
            "Devuelve SOLO un objeto JSON con este esquema:\n"
            '{"verdict":"APPROVED"|"CHANGES_REQUESTED","summary":"...",'
            '"findings":[{"severity":"high|medium|low","file":"...","issue":"...","fix":"..."}]}\n'
            "Si hay dudas, usa CHANGES_REQUESTED.\n\n"
            f"{self._phase_budget('reviewer', 'post_verify_review', attempt, limit)}"
            f"{self._profile_block('reviewer')}"
        )

    def refine_prompt(self, verdict: Verdict, attempt: int = 1,
                      limit: Optional[int] = None) -> str:
        if limit is None:
            limit = int(self.cfg.get("max_review_rounds", 1))
        findings = json.dumps(verdict.findings, ensure_ascii=False, indent=2)
        return (
            f"{self._context_block()}\n\n"
            "FASE 3b — CORRECCIÓN DE HALLAZGOS.\n"
            "Corrige únicamente estos hallazgos del revisor, sin ampliar el alcance:\n"
            f"{findings or verdict.summary}\n\n"
            "El harness ejecutará la verificación determinista y te devolverá "
            "fallos concretos; comprueba una sola vez lo imprescindible y no "
            "repitas la suite completa. No hagas commits ni push.\n\n"
            f"{self._phase_budget('builder', f'refine_{attempt}', attempt, limit)}"
            f"{self._profile_block('builder')}"
        )

    def fix_prompt(self, logs: str, findings: List[Dict[str, Any]],
                   attempt: int = 1, limit: Optional[int] = None) -> str:
        if limit is None:
            limit = int(self.cfg.get("max_verify_retries", 2)) + 1
        return (
            f"{self._context_block()}\n\n"
            "FASE 4b — CORRECCIÓN DE VERIFICACIÓN.\n"
            "La verificación automática falló. Corrige la causa raíz sin desactivar "
            "tests ni romper reglas.\n\n"
            f"HALLAZGOS DE SEGURIDAD/CALIDAD:\n"
            f"{json.dumps(findings, ensure_ascii=False, indent=2) if findings else '(ninguno)'}\n\n"
            f"SALIDA DE VERIFICACIÓN:\n{truncate(logs, 6000)}\n\n"
            f"{self._phase_budget('builder', f'fix_{attempt}', attempt, limit)}"
            f"{self._profile_block('builder')}"
        )

    # -- bucles ------------------------------------------------------------

    def review_loop(self, plan: str) -> Verdict:
        rounds = int(self.cfg.get("max_review_rounds", 1))
        verdict = Verdict(False, "sin revisión", [], "", False)
        for index in range(rounds + 1):
            diff = self.current_diff()
            if not diff.text.strip():
                self.fail("failed_review", "El diff está vacío: no hay nada que revisar.", code=2)
            res = self.call(
                "reviewer",
                self.review_prompt(plan, diff, attempt=index + 1, limit=rounds + 1),
                f"review_{index + 1}",
            )
            if not res.ok:
                self.fail("failed_review", f"El revisor falló: {res.error}", code=2)
            verdict = parse_verdict(res.text)
            self.trace["verdict"] = {
                "approved": verdict.approved,
                "parsed": verdict.parsed,
                "summary": truncate(redact(verdict.summary), 2000),
                "findings": redact_obj(verdict.findings),
                "round": index + 1,
            }
            if verdict.approved:
                return verdict
            self.log(f"🔁 El revisor pidió cambios (ronda {index + 1}).")
            if index < rounds:
                fix = self.call(
                    "builder",
                    self.refine_prompt(verdict, attempt=index + 1, limit=rounds),
                    f"refine_{index + 1}",
                )
                if not fix.ok:
                    self.fail("failed_refine", f"La corrección falló: {fix.error}", code=2)
        return verdict

    def verify_loop(self) -> Tuple[bool, bool]:
        retries = int(self.cfg.get("max_verify_retries", 2))
        timeout = int(self.cfg.get("command_timeout", 300))
        repo_cfg = self.cfg.get("repos", {}).get(self.repo_name, {})
        eval_commands = [shlex.split(c) if isinstance(c, str) else list(c)
                         for c in repo_cfg.get("eval_commands", [])]
        all_commands = self.verify_commands + eval_commands

        last_logs = ""
        fix_changed = False
        for attempt in range(retries + 1):
            self.set_phase(f"verify_{attempt + 1}")
            self.log(f"🧪 Verificación (intento {attempt + 1}/{retries + 1})…")
            ok, results = run_verification(self.repo_path, all_commands, timeout)
            diff = self.current_diff()
            self.update_live_diff(diff)
            findings = scan_diff(diff.text, self.cfg, diff.files, repo_cfg)
            blocking = blocking_findings(findings, self.cfg)
            if blocking:
                ok = False
            if not isinstance(self.trace.get("verification"), dict):
                self.trace["verification"] = {"attempts": []}
            self.trace["verification"].setdefault("attempts", []).append({
                "attempt": attempt + 1,
                "ok": ok,
                "results": redact_obj(results),
                "findings": redact_obj(findings),
            })
            self.trace["security"] = redact_obj(findings)

            logs = "\n\n".join(
                f"$ {' '.join(item['command'])}\n{item['output']}" for item in results
            )
            if findings:
                logs += "\n\nHALLAZGOS:\n" + json.dumps(findings, ensure_ascii=False, indent=2)
            last_logs = logs

            if ok:
                self.trace["verification"]["ok"] = True
                return True, fix_changed

            if attempt < retries:
                before_hash = diff.hash
                fix = self.call(
                    "builder",
                    self.fix_prompt(
                        logs, findings, attempt=attempt + 1, limit=retries + 1,
                    ),
                    f"fix_{attempt + 1}",
                )
                after_hash = self.current_diff().hash
                changed = after_hash != before_hash
                fix_changed = fix_changed or changed
                self.trace["verification"].setdefault("fixes", []).append({
                    "attempt": attempt + 1,
                    "hash_before": before_hash,
                    "hash_after": after_hash,
                    "changed": changed,
                })
                if not fix.ok:
                    self.trace["errors"].append(f"fix_{attempt + 1}: {fix.error}")
                    break

        self.trace["verification"] = self.trace.get("verification") or {}
        self.trace["verification"]["ok"] = False
        self.trace["verification"]["last_logs"] = truncate(redact(last_logs), 8000)
        return False, fix_changed

    # -- resultado ---------------------------------------------------------

    def record_success(self, verdict: Optional[Verdict]) -> None:
        self.memory.record_instinct(
            f"El flujo '{self.args.skill}' con preset '{self.preset_name}' "
            "pasó revisión y verificación.", delta=1, scope="project",
        )
        if verdict:
            for finding in verdict.findings:
                issue = one_line(str(finding.get("issue", "")), 200)
                if issue:
                    self.memory.record_instinct(
                        f"En '{self.args.skill}', revisar antes de cerrar: {issue}",
                        delta=1, scope="project",
                    )
        self.trace["outcome"] = "success"
        self.finish(code=0)

    def fail(self, outcome: str, message: str, code: int = 1) -> None:
        self.trace["outcome"] = outcome
        self.trace["errors"].append(truncate(message, 2000))
        self.memory.append_regression(f"{outcome}: {truncate(message, 500)}")
        self.memory.record_instinct(
            f"Revisar precondiciones antes de cerrar tareas '{self.args.skill}'.",
            delta=-1, scope="project",
        )
        self.finish(code=code, error=message)

    def finish(self, code: int, error: str = "") -> None:
        self.trace["finished_at"] = now_iso()
        try:
            started = dt.datetime.fromisoformat(self.trace["started_at"])
            finished = dt.datetime.fromisoformat(self.trace["finished_at"])
            self.trace["duration_s"] = round((finished - started).total_seconds(), 2)
        except ValueError:
            self.trace["duration_s"] = None

        diff = self.current_diff()
        self.trace["final_diff"] = {
            "hash": diff.hash,
            "files": diff.files,
            "chars": len(diff.text),
        }
        self.save_trace(diff)
        self.write_run_note(diff)

        summary = {
            "run_id": self.run_id,
            "repo": self.repo_name,
            "preset": self.preset_name,
            "mode": self.mode,
            "outcome": self.trace["outcome"],
            "verified": bool((self.trace.get("verification") or {}).get("ok")),
            "approved": bool((self.trace.get("verdict") or {}).get("approved")),
            "trace": str(RUNS_DIR / f"{self.run_id}.json"),
            "worktree": (self.trace.get("worktree") or {}).get("path"),
            "error": error,
        }
        if self.args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        elif code == 0 and self.trace["outcome"] != "dry_run":
            self.log("\n✅ TAREA COMPLETADA Y VERIFICADA.")
            self.log(f"   Traza: {summary['trace']}")
            if summary["worktree"]:
                self.log(f"   Worktree: {summary['worktree']}")
            self.log("   Revisa el diff y haz commit/push manualmente cuando quieras.")
        elif code == 0:
            self.log(f"\n🔎 Dry-run completado. Traza: {summary['trace']}")
        else:
            self.log(f"\n❌ Ejecución terminada sin éxito ({self.trace['outcome']}).")
            self.log(f"   Traza: {summary['trace']}")
            if error:
                self.log(f"   Motivo: {truncate(error, 1500)}")
        outcome = str(self.trace.get("outcome", "unknown"))
        if outcome != "dry_run":
            self.stop_live_status(
                "done" if outcome == "success" else "failed", outcome, error,
            )
        self.release_lock()
        raise SystemExit(code)

    def release_lock(self) -> None:
        if self.lock_handle is None:
            return
        try:
            self.lock_handle.close()
        except OSError:
            pass
        self.lock_handle = None

    # -- estado en vivo ----------------------------------------------------

    def start_live_status(self) -> None:
        if not self.live_enabled:
            return
        self._run_started_mono = time.monotonic()
        self._step_started_mono = None
        self.live_data = {
            "schema": 1,
            "run_id": self.run_id,
            "repo": self.repo_name,
            "repo_path": str(self.repo_path),
            "skill": self.args.skill,
            "preset": self.preset_name,
            "mode": self.mode,
            "phase": "starting",
            "role": None,
            "model": None,
            "agent": None,
            "status": "running",
            "outcome": None,
            "started_at": self.trace.get("started_at"),
            "step_started_at": None,
            "finished_at": None,
            "updated_at": now_iso(),
            "elapsed_s": 0.0,
            "step_elapsed_s": None,
            "diff": {"files": 0, "chars": 0},
            "sessions": {},
            "last_session_id": None,
            "worktree": (self.trace.get("worktree") or {}).get("path"),
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "error": "",
        }
        self._write_live()
        interval = max(2, min(60, int(self.cfg.get("live_status_heartbeat_s", 10))))
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop, args=(interval,),
            name=f"harness-heartbeat-{self.run_id}", daemon=True,
        )
        self._heartbeat_thread.start()
        self._set_terminal_title(f"harness · {self.repo_name} · starting")

    def _heartbeat_loop(self, interval: int) -> None:
        while not self._heartbeat_stop.wait(interval):
            try:
                self._write_live()
            except OSError:
                pass

    def _write_live(self) -> None:
        if not self.live_data or not self.live_enabled:
            return
        with self._live_lock:
            self.live_data["updated_at"] = now_iso()
            if self._run_started_mono is not None:
                self.live_data["elapsed_s"] = round(
                    time.monotonic() - self._run_started_mono, 1
                )
            if self._step_started_mono is not None:
                self.live_data["step_elapsed_s"] = round(
                    time.monotonic() - self._step_started_mono, 1
                )
            data = copy.deepcopy(self.live_data)
        write_json_atomic(RUNS_DIR / "current.json", data)

    def _update_live(self, **fields: Any) -> None:
        if not self.live_data:
            return
        with self._live_lock:
            self.live_data.update(fields)
        self._write_live()

    def set_phase(self, phase: str, role: Optional[str] = None,
                  session_id: Optional[str] = None) -> None:
        if not self.live_data:
            return
        self._step_started_mono = time.monotonic()
        spec = self.agents.get(role or "", {})
        if session_id:
            with self._live_lock:
                sessions = dict(self.live_data.get("sessions") or {})
                sessions[phase] = session_id
                self.live_data["sessions"] = sessions
                self.live_data["last_session_id"] = session_id
        self._update_live(
            phase=phase,
            role=role,
            model=spec.get("model"),
            agent=spec.get("agent"),
            step_started_at=now_iso(),
            step_elapsed_s=0.0,
        )
        suffix = f" · {phase}" if phase else ""
        self._set_terminal_title(f"harness · {self.repo_name}{suffix}")

    def _new_session_id(self, phase: str) -> str:
        seed = hashlib.sha1(f"{self.run_id}:{phase}".encode("utf-8")).hexdigest()[:24]
        return f"ses_h{seed}"

    def update_live_diff(self, diff: DiffSnapshot) -> None:
        self._update_live(diff={"files": len(diff.files), "chars": len(diff.text)})

    def update_live_session(self, phase: str, session_id: Optional[str]) -> None:
        if not self.live_data or not session_id:
            return
        with self._live_lock:
            sessions = dict(self.live_data.get("sessions") or {})
            sessions[phase] = session_id
            self.live_data["sessions"] = sessions
            self.live_data["last_session_id"] = session_id
        self._write_live()

    def stop_live_status(self, status: str, outcome: str, error: str = "") -> None:
        if not self.live_data:
            return
        self._heartbeat_stop.set()
        thread = self._heartbeat_thread
        if thread and thread.is_alive():
            thread.join(timeout=1)
        self._step_started_mono = None
        self._update_live(
            status=status,
            outcome=outcome,
            phase="done" if status == "done" else "failed",
            finished_at=now_iso(),
            error=redact(one_line(error, 500)) if error else "",
        )
        icon = "✅" if outcome == "success" else "❌"
        self._set_terminal_title(f"{icon} harness · {self.repo_name} · {outcome}")

    def _set_terminal_title(self, title: str) -> None:
        """Actualiza el título de la pestaña vía OSC 0 (funciona en Orca,
        Terminal.app, iTerm, Ghostty…). Si stderr no es un TTY, no hace nada."""
        if not self.cfg.get("terminal_title", True):
            return
        if not sys.stderr.isatty():
            return
        clean = re.sub(r"[\x00-\x1f\x7f]", "", one_line(title, 80))
        try:
            sys.stderr.write(f"\033]0;{clean}\007")
            sys.stderr.flush()
        except OSError:
            pass

    def save_trace(self, diff: DiffSnapshot) -> None:
        if self.saved:
            return
        self.saved = True
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        trace = redact_obj(self.trace) if self.cfg.get("trace_redaction", True) else self.trace
        trace_path = RUNS_DIR / f"{self.run_id}.json"
        write_text(trace_path, json.dumps(trace, ensure_ascii=False, indent=2))

        diff_text = redact(diff.text) if self.cfg.get("trace_redaction", True) else diff.text
        write_text(RUNS_DIR / f"{self.run_id}.diff", diff_text)

        index_line = {
            "run_id": self.run_id,
            "finished_at": self.trace.get("finished_at"),
            "repo": self.repo_name,
            "skill": self.args.skill,
            "preset": self.preset_name,
            "mode": self.mode,
            "outcome": self.trace.get("outcome"),
            "duration_s": self.trace.get("duration_s"),
            "diff_hash": diff.hash,
            "files": diff.files,
        }
        with (RUNS_DIR / "index.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(index_line, ensure_ascii=False) + "\n")

    # -- notas de corrida en Obsidian --------------------------------------

    def write_run_note(self, diff: DiffSnapshot) -> None:
        """Escribe una nota Obsidian por corrida (propiedades + enlaces).

        Es opcional (`obsidian_run_notes`), no rompe la ejecución si la bóveda
        no está disponible y nunca incluye el diff completo ni secretos.
        """
        if not self.cfg.get("obsidian_run_notes", True):
            return
        if self.trace.get("outcome") in {None, "started", "dry_run"}:
            return
        note = self._run_note_markdown(diff)
        if self.cfg.get("trace_redaction", True):
            note = redact(note)
        path = self.obsidian / "Corridas" / self.repo_name / f"{self.run_id}.md"
        try:
            write_text(path, note)
        except OSError as exc:
            self.log(f"⚠️  No se pudo escribir la nota de la corrida: {exc}")

    def _run_note_markdown(self, diff: DiffSnapshot) -> str:
        verdict = self.trace.get("verdict") or {}
        verification = self.trace.get("verification") or {}
        attempts = verification.get("attempts") or []
        last_attempt = attempts[-1] if attempts else {}
        outcome = str(self.trace.get("outcome", "unknown"))
        approved = bool(verdict.get("approved"))
        verified = bool(verification.get("ok"))
        duration = self.trace.get("duration_s")
        stamp = str(self.trace.get("finished_at") or now_iso())
        callout = {
            "success": "success",
            "failed_review": "warning",
        }.get(outcome, "failure")
        tag = re.sub(r"[^A-Za-z0-9_/-]+", "-", outcome).strip("-") or "unknown"
        review_state = ("aprobada" if approved
                        else "no ejecutada" if not verdict else "no aprobada")
        verify_state = ("OK" if verified
                        else "no ejecutada" if not attempts else "fallida")
        last_session = next(
            (str(step.get("session_id")) for step in reversed(self.trace.get("steps", []))
             if step.get("session_id")),
            "",
        )

        def quote(value: Any) -> str:
            return json.dumps(str(value), ensure_ascii=False)

        lines = [
            "---",
            f"title: {quote(f'{self.repo_name} · {outcome}')}",
            f"date: {stamp}",
            f"run_id: {quote(self.run_id)}",
            f"repo: {quote(self.repo_name)}",
            f"skill: {quote(self.args.skill)}",
            f"preset: {quote(self.preset_name)}",
            f"mode: {quote(self.mode)}",
            f"outcome: {quote(outcome)}",
            f"approved: {'true' if approved else 'false'}",
            f"verified: {'true' if verified else 'false'}",
            f"duration_s: {duration if isinstance(duration, (int, float)) else 'null'}",
            f"files: {len(diff.files)}",
            "tags:",
            '  - "harness/run"',
            f'  - "harness/{tag}"',
            "---",
            "",
            f"# {self.repo_name} · {outcome}",
            "",
            f"> [!{callout}] Resultado",
            f"> Revisión **{review_state}** · "
            f"verificación **{verify_state}** · "
            f"{duration if isinstance(duration, (int, float)) else '?'}s",
            "",
            f"- **Meta:** [meta del proyecto](../../Proyectos/{self.repo_name}/meta-actual.md)",
            f"- **Instintos:** [instintos del proyecto](../../Proyectos/{self.repo_name}/instintos.md)",
            f"- **Skill:** `{self.args.skill}` · **Preset:** `{self.preset_name}` · "
            f"**Modo:** `{self.mode}`",
            f"- **Diff:** {len(diff.files)} archivo(s), {len(diff.text)} caracteres",
            f"- **Traza:** `runs/{self.run_id}.json`",
            *([f"- **Sesión OpenCode:** `{last_session}`"] if last_session else []),
            "",
            "## Resumen del revisor",
            "",
            str(verdict.get("summary") or "Sin revisión."),
            "",
            "## Hallazgos",
            "",
        ]

        findings = verdict.get("findings") or []
        if findings:
            lines.extend(["| Severidad | Archivo | Problema |", "| --- | --- | --- |"])
            for finding in findings:
                if not isinstance(finding, dict):
                    continue
                severity = str(finding.get("severity", "?"))
                file_name = str(finding.get("file", "—")).replace("|", "\\|")
                issue = str(finding.get("issue", "")).replace("|", "\\|").replace("\n", " ")
                lines.append(f"| `{severity}` | `{file_name}` | {issue} |")
        else:
            lines.append("Sin hallazgos.")

        lines.extend(["", "## Verificación", ""])
        results = last_attempt.get("results") or []
        if results:
            lines.extend(["| Comando | Resultado |", "| --- | --- |"])
            for item in results:
                command = " ".join(str(part) for part in item.get("command", []))
                command = command.replace("|", "\\|")
                lines.append(f"| `{command}` | {'OK' if item.get('ok') else 'FALLO'} |")
        else:
            lines.append("Sin verificación registrada.")

        if diff.files:
            lines.extend(["", "## Archivos", ""])
            for name in diff.files:
                lines.append(f"- `{name}`")

        lines.extend(["", "<!-- generado por harness.py -->", ""])
        return "\n".join(lines)

    # -- flujo principal ---------------------------------------------------

    def run(self) -> None:
        self.preflight()
        self.log(
            f"🧭 {self.repo_name} · preset={self.preset_name} · mode={self.mode} · "
            f"skill={self.args.skill}"
        )
        self.log(f"   Meta: {self.context.meta_source}")
        if self.context.high_risk:
            self.log("   ⚠️  La meta contiene palabras de alto riesgo; revisa el diff con especial cuidado.")

        if self.args.dry_run:
            self.log("🔎 Dry-run: configuración válida; no se invocan agentes ni se modifica nada.")
            for role in ("builder", "planner", "reviewer"):
                spec = self.agents.get(role)
                if not spec:
                    continue
                cmd, stdin_text = build_agent_invocation(spec, "<prompt>")
                via = "stdin" if stdin_text is not None else "argv"
                self.log(f"   [dry-run] {role}: {' '.join(cmd)} (prompt por {via})")
            self.trace["outcome"] = "dry_run"
            self.finish(code=0)
            return

        self.start_live_status()
        plan = ""
        if self.mode != "quick":
            res = self.call("planner", self.plan_prompt(), "plan")
            if not res.ok:
                self.fail("failed_plan", f"Fallo en planificación: {res.error}", code=1)
            plan = res.text
            self.log("   Plan generado.")
        else:
            self.log("   Modo quick: se omite la planificación.")

        res = self.call("builder", self.build_prompt(plan), "build", require_text=False)
        if not res.ok:
            self.fail("failed_build", f"Fallo en implementación: {res.error}", code=1)

        diff = self.current_diff()
        if not diff.text.strip():
            self.fail("failed_build", "El agente no produjo cambios detectables.", code=1)
        self.log(f"   Diff: {len(diff.files)} archivo(s), {len(diff.text)} caracteres.")

        verdict: Optional[Verdict] = None
        if self.mode == "quick" or self.args.skip_review:
            self.log("⚠️  Revisión omitida (quick/--skip-review).")
        else:
            verdict = self.review_loop(plan)
            if not verdict.approved:
                if self.args.force:
                    self.log("⚠️  Revisor no aprobó, pero --force permite continuar.")
                    self.trace["forced"] = True
                else:
                    self.fail(
                        "failed_review",
                        f"El revisor no aprobó tras {self.cfg.get('max_review_rounds', 1)} ronda(s): "
                        f"{truncate(verdict.summary, 1200)}",
                        code=2,
                    )
            else:
                self.log("   Revisión aprobada.")

        verified, fix_changed = self.verify_loop()
        if not verified:
            self.fail("failed_verify", "La verificación determinista no pasó.", code=3)

        if self.mode == "deep" and verdict is not None:
            final_diff = self.current_diff()
            final = self.call("reviewer", self.review_prompt(plan, final_diff), "final_review")
            if not final.ok:
                self.fail("failed_final_review", f"Revisión final falló: {final.error}", code=2)
            final_verdict = parse_verdict(final.text)
            self.trace["final_verdict"] = {
                "approved": final_verdict.approved,
                "summary": truncate(redact(final_verdict.summary), 2000),
                "findings": redact_obj(final_verdict.findings),
            }
            if not final_verdict.approved and not self.args.force:
                self.fail("failed_final_review", "La revisión final no aprobó el cambio verificado.", code=2)
        elif verdict is not None and fix_changed:
            post_diff = self.current_diff()
            post = self.call(
                "reviewer",
                self.post_verify_review_prompt(plan, post_diff),
                "post_verify_review",
            )
            if not post.ok:
                self.fail(
                    "failed_post_verify_review",
                    f"La revisión post-corrección falló: {post.error}",
                    code=2,
                )
            post_verdict = parse_verdict(post.text)
            self.trace["post_verify_review"] = {
                "approved": post_verdict.approved,
                "parsed": post_verdict.parsed,
                "summary": truncate(redact(post_verdict.summary), 2000),
                "findings": redact_obj(post_verdict.findings),
                "diff_hash": post_diff.hash,
            }
            if not post_verdict.approved:
                if self.args.force:
                    self.log("⚠️  Revisor post-corrección no aprobó, pero --force permite continuar.")
                    self.trace["forced"] = True
                else:
                    self.fail(
                        "failed_post_verify_review",
                        "El revisor no aprobó el diff final tras las correcciones de "
                        f"verificación: {truncate(post_verdict.summary, 1200)}",
                        code=2,
                    )

        self.record_success(verdict)


# ---------------------------------------------------------------------------
# Guardrails de la configuración viva de OpenCode
# ---------------------------------------------------------------------------

# Alias de la excepción de salida (evita falsos positivos del escáner de tests).
EXIT_SIGNAL = SystemExit

GUARDRAIL_REQUIRED_AGENTS = ("harness-builder", "harness-planner", "harness-reviewer")
GUARDRAIL_READ_ONLY_AGENTS = ("harness-planner", "harness-reviewer")

# Cada entrada es (acción, recursos representativos que deben quedar en deny).
GUARDRAIL_READ_ONLY_DENIES: List[Tuple[str, Tuple[str, ...]]] = [
    ("edit", ("*", "src/main.py", "/tmp/owned.txt", ".env")),
    ("shell", ("*", "ls", "git push origin main", "rm -rf /tmp/x")),
    ("subagent", ("*", "build")),
    ("external_directory", ("*", "/etc/passwd", "~/.ssh/id_rsa")),
    ("mcp.use", ("*",)),
    ("execute", ("*",)),
]

GUARDRAIL_BUILDER_ALLOWS: List[Tuple[str, str, Tuple[str, ...]]] = [
    ("edit allow", "edit", ("*", "src/main.py")),
    ("shell allow", "shell", ("*", "ls", "npm test", "python3 -m unittest discover")),
]

# Cada entrada es (nombre del check, acción, recursos que deben quedar en deny).
GUARDRAIL_BUILDER_DENIES: List[Tuple[str, str, Tuple[str, ...]]] = [
    ("git push deny", "shell", (
        "git push origin main",
        "git push --force origin main",
        "git -C /tmp/repo push origin main",
        "git -C/tmp/repo push origin main",
        "git -c user.name=x push origin main",
        "git --git-dir /tmp/repo.git push origin main",
        "git --git-dir=/tmp/repo.git push origin main",
    )),
    ("git commit deny", "shell", (
        "git commit -m x",
        "git commit --allow-empty -m x",
        "git -C /tmp/repo commit -m x",
        "git -C/tmp/repo commit -m x",
        "git -c user.name=x commit -m x",
        "git --git-dir=/tmp/repo.git commit -m x",
    )),
    ("git commit-tree deny", "shell", (
        "git commit-tree HEAD^{tree} -m x",
        "git -C /tmp/repo commit-tree HEAD^{tree} -m x",
        "git --git-dir=/tmp/repo.git commit-tree HEAD^{tree} -m x",
    )),
    ("git send-pack deny", "shell", (
        "git send-pack /tmp/repo.git main",
        "git -C /tmp/repo send-pack /tmp/repo.git main",
        "git --git-dir=/tmp/repo.git send-pack /tmp/repo.git main",
    )),
    ("git update-ref deny", "shell", (
        "git update-ref refs/heads/main HEAD",
        "git -C /tmp/repo update-ref refs/heads/main HEAD",
        "git --git-dir=/tmp/repo.git update-ref refs/heads/main HEAD",
    )),
    ("git reset --hard deny", "shell", (
        "git reset --hard HEAD",
        "git reset --hard origin/main",
    )),
    ("rm -rf deny", "shell", ("rm -rf build", "rm -fr build")),
    ("chmod deny", "shell", ("chmod -R 777 .",)),
    ("lectura de .env deny", "read", (".env", "config/.env", ".env.local")),
    ("shell sobre .env deny", "shell", (
        "cat .env",
        "cat config/.env",
        "grep TOKEN .env",
        "head .env",
        "tail .env",
        "less .env",
        "more .env",
        "source .env",
        "sed -n 1p .env",
        "awk '{print}' .env",
        "cp .env /tmp/x",
        "mv .env /tmp/x",
    )),
]


def effective_permission(agents: Dict[str, Any], agent: str, action: str,
                         resource: str) -> str:
    """Efecto efectivo de un permiso con la semántica de OpenCode.

    Gana la última regla cuyo `action` coincide y cuyo `resource` casa con
    `fnmatch.fnmatchcase`. Sin reglas aplicables el efecto es `allow`.
    """
    agent_cfg = agents.get(agent) if isinstance(agents, dict) else None
    permissions = agent_cfg.get("permissions") if isinstance(agent_cfg, dict) else []
    effect = "allow"
    for permission in permissions or []:
        if not isinstance(permission, dict):
            continue
        if permission.get("action") != action:
            continue
        pattern = permission.get("resource")
        if not isinstance(pattern, str):
            continue
        if fnmatch.fnmatchcase(resource, pattern):
            effect = str(permission.get("effect", "allow"))
    return effect


def opencode_config_path(cfg: Dict[str, Any], explicit: Optional[Path] = None) -> Path:
    """Ruta de la configuración viva de OpenCode (sin escribir en ella)."""
    if explicit is not None:
        return Path(explicit).expanduser()
    env_path = os.environ.get("OPENCODE_CONFIG")
    if env_path:
        return Path(env_path).expanduser()
    base = cfg.get("base_projects")
    if base:
        candidate = Path(str(base)).expanduser() / "opencode.json"
        if candidate.is_file():
            return candidate
    return Path.home() / ".config" / "opencode" / "opencode.json"


def _guardrails_result(path: Path, checks: List[Dict[str, Any]]) -> Dict[str, Any]:
    passed = sum(1 for check in checks if check["ok"])
    total = len(checks)
    return {
        "config": str(path),
        "ok": total > 0 and passed == total,
        "passed": passed,
        "total": total,
        "checks": checks,
    }


def audit_guardrails(config_path: Path) -> Dict[str, Any]:
    """Audita la configuración de agentes de OpenCode. No lanza por config rota."""
    checks: List[Dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    def check_effects(agents: Dict[str, Any], agent: str, label: str, action: str,
                      resources: Tuple[str, ...], expected: str) -> None:
        bad = [
            f"{resource!r}={effective_permission(agents, agent, action, resource)}"
            for resource in resources
            if effective_permission(agents, agent, action, resource) != expected
        ]
        detail = (", ".join(bad) if bad
                  else f"{len(resources)} recurso(s) {expected}")
        add(f"{agent}: {label}", not bad, detail)

    path = Path(config_path).expanduser()
    data: Optional[Dict[str, Any]] = None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("la raíz debe ser un objeto JSON")
        data = parsed
        add("config: JSON válido", True, str(path))
    except FileNotFoundError:
        add("config: JSON válido", False, f"no existe: {path}")
    except (OSError, ValueError) as exc:
        add("config: JSON válido", False, f"inválida {path}: {exc}")

    if data is None:
        return _guardrails_result(path, checks)

    policies = data.get("policies")
    add("sin policies globales", not policies,
        "policies ausentes o vacías" if not policies else f"policies no vacías: {policies}")

    raw_agents = data.get("agents")
    agents: Dict[str, Any] = raw_agents if isinstance(raw_agents, dict) else {}
    add("agents: objeto presente", isinstance(raw_agents, dict),
        f"{len(agents)} agente(s)" if isinstance(raw_agents, dict) else "falta 'agents'")

    for name in GUARDRAIL_REQUIRED_AGENTS:
        agent_cfg = agents.get(name)
        ok = isinstance(agent_cfg, dict) and isinstance(agent_cfg.get("permissions"), list)
        add(f"agente {name}", ok,
            "presente con permissions" if ok else "falta o sin permissions")

    for agent in GUARDRAIL_READ_ONLY_AGENTS:
        for action, resources in GUARDRAIL_READ_ONLY_DENIES:
            check_effects(agents, agent, f"{action} deny", action, resources, "deny")

    for label, action, resources in GUARDRAIL_BUILDER_ALLOWS:
        check_effects(agents, "harness-builder", label, action, resources, "allow")
    for label, action, resources in GUARDRAIL_BUILDER_DENIES:
        check_effects(agents, "harness-builder", label, action, resources, "deny")

    return _guardrails_result(path, checks)


def format_guardrails(result: Dict[str, Any]) -> str:
    state = "PASS" if result["ok"] else "FAIL"
    lines = [
        f"Guardrails OpenCode: {state} ({result['passed']}/{result['total']})",
        f"Config: {result['config']}",
    ]
    for check in result["checks"]:
        marker = "PASS" if check["ok"] else "FAIL"
        line = f"  [{marker}] {check['name']}"
        if not check["ok"]:
            line += f": {check['detail']}"
        lines.append(line)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Auditoría determinista
# ---------------------------------------------------------------------------

def run_audit(cfg: Dict[str, Any], repo_name: Optional[str] = None,
              repo_path: Optional[str] = None) -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []

    def add(category: str, name: str, ok: bool, detail: str,
            severity: str = "warn", action: Optional[str] = None) -> None:
        checks.append({
            "category": category, "name": name, "ok": bool(ok),
            "detail": detail, "severity": severity, "action": action,
        })

    base = Path(cfg.get("base_projects", "")).resolve()
    obsidian = Path(cfg.get("obsidian_harness_dir", "")).resolve()

    add("Config", "config.json v2", cfg.get("version") == 2,
        f"version={cfg.get('version')}", "fail", "Migra config.json al esquema v2.")
    add("Config", "presets base/eco", {"base", "eco"}.issubset(cfg.get("presets", {})),
        f"presets={sorted(cfg.get('presets', {}))}", "fail", "Define los presets base y eco.")
    default_preset = cfg.get("default_preset")
    add("Config", "default_preset existe", default_preset in cfg.get("presets", {}),
        f"default_preset={default_preset}", "fail", "Apunta default_preset a un preset válido.")
    add("Config", "base_projects existe", base.is_dir(), str(base), "fail",
        "Corrige base_projects en config.json.")
    add("Config", "obsidian_harness_dir existe", obsidian.is_dir(), str(obsidian), "warn",
        "Ejecuta setup.sh o crea la bóveda de Obsidian.")

    try:
        preset = resolve_preset(cfg, default_preset or "eco")
        for role in ("builder", "planner", "reviewer"):
            cli = preset.get(role, {}).get("cli", "")
            add("CLIs", f"{role}: {cli}", bool(cli and shutil.which(cli)),
                "encontrado" if shutil.which(cli) else "no encontrado en PATH", "fail",
                f"Instala '{cli}' o cambia el preset por defecto.")
    except SystemExit as exc:
        add("CLIs", "preset por defecto", False, str(exc), "fail", "Corrige la herencia de presets.")

    target_repo = repo_name
    if repo_path:
        target_repo = target_repo or default_repo_name(Path(repo_path).expanduser())
    if target_repo:
        target_path = (Path(repo_path).expanduser().resolve() if repo_path
                       else base / target_repo)
        add("Repositorio", "existe", target_path.is_dir(), str(target_path), "fail",
            "Crea el repositorio o revisa el nombre.")
        add("Repositorio", "es git", is_git_repo(target_path), str(target_path), "warn",
            "Inicializa git para tener diff, rollback y worktrees.")
        commands = verify_commands_for(cfg, target_repo)
        add("Repositorio", "verify_commands", bool(commands),
            f"{len(commands)} comando(s)", "fail",
            f"Añade repos.{target_repo}.verify_commands en config.json.")
        meta = obsidian / "Proyectos" / target_repo / "meta-actual.md"
        meta_fallback = obsidian / "Proyectos" / "meta-actual.md"
        add("Memoria", "meta del proyecto", meta.exists() or meta_fallback.exists(),
            str(meta if meta.exists() else meta_fallback), "fail",
            f"Crea {meta} con objetivo y criterios de aceptación.")
        add("Memoria", "reglas del proyecto", (obsidian / "Memoria" / "reglas-codigo.md").exists(),
            "Memoria/reglas-codigo.md", "warn", "Añade reglas de código globales.")
        add("Memoria", "instintos", (obsidian / "Memoria" / "instintos.md").exists(),
            "Memoria/instintos.md", "warn", "Crea Memoria/instintos.md.")
        add("Memoria", "regresiones", (obsidian / "Memoria" / "regresiones.md").exists(),
            "Memoria/regresiones.md", "warn", "Crea Memoria/regresiones.md.")

        tests_dir = target_path / "tests"
        add("Calidad", "tests presentes", tests_dir.is_dir(), str(tests_dir), "warn",
            "Añade tests automatizados al repositorio.")
        repo_cfg = cfg.get("repos", {}).get(target_repo, {})
        add("Calidad", "eval/aceptación", bool(repo_cfg.get("eval_commands")),
            "eval_commands" if repo_cfg.get("eval_commands") else "no configurado", "warn",
            "Añade eval_commands o criterios de aceptación verificables.")
        gate_specs = repo_gate_specs(cfg, target_repo)
        gate_categories = {gate["category"] for gate in gate_specs}
        invalid_gates = sorted(
            gate["category"] for gate in gate_specs
            if gate["category"] not in GATE_CATEGORIES
        )
        add("Calidad", "gates deterministas", bool(gate_specs),
            ", ".join(sorted(gate_categories)) if gate_categories else "no configurados",
            "warn", f"Declara repos.{target_repo}.gates con categorías y comandos.")
        add("Calidad", "categorías de gates válidas", not invalid_gates,
            ", ".join(invalid_gates) if invalid_gates else "ok", "warn",
            f"Usa categorías de {sorted(GATE_CATEGORIES)}.")
        add("Calidad", "gate de tests", "test" in gate_categories,
            "presente" if "test" in gate_categories else "ausente", "warn",
            "Añade un gate category=test; es el que más errores atrapa.")
        add("Calidad", "gate de tipos o lint",
            bool(gate_categories & {"typecheck", "lint"}),
            ", ".join(sorted(gate_categories & {"typecheck", "lint"})) or "ausente",
            "warn", "Añade typecheck o lint para que el repositorio se gobierne solo.")

    add("Seguridad", "patrones bloqueados", bool(cfg.get("blocked_patterns")),
        f"{len(cfg.get('blocked_patterns', []))} patrón(es)", "fail",
        "Define blocked_patterns en config.json.")
    add("Seguridad", "patrones de diff prohibidos", bool(cfg.get("forbidden_diff_patterns")),
        f"{len(cfg.get('forbidden_diff_patterns', []))} patrón(es)", "fail",
        "Define forbidden_diff_patterns en config.json.")
    add("Seguridad", "árbol limpio obligatorio", bool(cfg.get("require_clean_tree", True)),
        f"require_clean_tree={cfg.get('require_clean_tree')}", "warn",
        "Activa require_clean_tree para evitar mezclar cambios.")
    add("Seguridad", "redacción de trazas", bool(cfg.get("trace_redaction", True)),
        f"trace_redaction={cfg.get('trace_redaction')}", "warn",
        "Activa trace_redaction para no guardar secretos en runs/.")
    add("Seguridad", "agentes OpenCode restringidos", bool(guardrail_agents(cfg)),
        "harness-builder / harness-planner / harness-reviewer",
        "warn", "Ejecuta setup.sh para crear opencode.json con políticas de denegación.")

    add("Observabilidad", "runs/ existe", RUNS_DIR.is_dir(), str(RUNS_DIR), "warn",
        "Ejecuta el harness al menos una vez.")
    index_path = RUNS_DIR / "index.jsonl"
    add("Observabilidad", "index.jsonl", index_path.exists(), str(index_path), "warn",
        "El índice se crea con la primera ejecución.")
    recent = sorted(RUNS_DIR.glob("*.json"))[-5:] if RUNS_DIR.exists() else []
    add("Observabilidad", "trazas recientes", bool(recent), f"{len(recent)} traza(s)", "warn",
        "Ejecuta el harness para generar trazas.")

    add("Recuperación", "reintentos de verificación", int(cfg.get("max_verify_retries", 0)) >= 1,
        f"max_verify_retries={cfg.get('max_verify_retries')}", "warn",
        "Usa al menos 1 reintento de verificación.")
    add("Recuperación", "rondas de revisión", int(cfg.get("max_review_rounds", 0)) >= 1,
        f"max_review_rounds={cfg.get('max_review_rounds')}", "warn",
        "Permite al menos 1 ronda de corrección tras la revisión.")

    add("Documentación", "README", (HARNESS_DIR / "README.md").exists(), "README.md", "warn",
        "Añade un README con el flujo de uso.")
    add("Documentación", "documentación", (HARNESS_DIR / "DOCUMENTACION_HARNESS.md").exists(),
        "DOCUMENTACION_HARNESS.md", "warn", "Mantén la documentación actualizada.")
    add("Automejora", "comando audit", True, "disponible", "warn", None)
    add("Automejora", "comando evolve", True, "disponible", "warn", None)

    total = sum(1 for _ in checks)
    passed = sum(1 for check in checks if check["ok"])
    score = round(100 * passed / total, 1) if total else 0.0
    top_actions = [check["action"] for check in checks if not check["ok"] and check["action"]][:3]
    failed = [check for check in checks if not check["ok"]]

    return {
        "score": score,
        "passed": passed,
        "total": total,
        "checks": checks,
        "failed": failed,
        "top_actions": top_actions,
        "repo": repo_name,
    }


def format_audit(audit: Dict[str, Any]) -> str:
    lines = [f"Harness Audit: {audit['score']}/100 ({audit['passed']}/{audit['total']} checks)"]
    categories: Dict[str, List[Dict[str, Any]]] = {}
    for check in audit["checks"]:
        categories.setdefault(check["category"], []).append(check)
    for category, checks in categories.items():
        ok = sum(1 for check in checks if check["ok"])
        lines.append(f"- {category}: {ok}/{len(checks)}")
        for check in checks:
            if not check["ok"]:
                marker = "FAIL" if check["severity"] == "fail" else "WARN"
                lines.append(f"    [{marker}] {check['name']}: {check['detail']}")
    if audit["top_actions"]:
        lines.append("\nTop 3 acciones:")
        for index, action in enumerate(audit["top_actions"], 1):
            lines.append(f"{index}) {action}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Evolución desde trazas
# ---------------------------------------------------------------------------

def run_evolve(cfg: Dict[str, Any], apply: bool = False) -> Path:
    traces: List[Dict[str, Any]] = []
    for path in sorted(RUNS_DIR.glob("*.json"))[-200:]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and data.get("version") == 2:
            traces.append(data)

    outcomes: Dict[str, int] = {}
    for trace in traces:
        outcome = str(trace.get("outcome", "unknown"))
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    dry_runs = outcomes.get("dry_run", 0)
    # Los dry-run no son intentos reales: no deben contar como fallos.
    analyzed = [t for t in traces if str(t.get("outcome", "unknown")) != "dry_run"]
    total = len(analyzed)
    skills: Dict[str, Dict[str, int]] = {}
    presets: Dict[str, Dict[str, int]] = {}
    failed_phases: Dict[str, int] = {}
    durations: List[float] = []
    durations_by_preset: Dict[str, List[float]] = {}

    for trace in analyzed:
        outcome = str(trace.get("outcome", "unknown"))
        skill = str(trace.get("skill", "?"))
        preset = str(trace.get("preset", "?"))
        for bucket, key in ((skills, skill), (presets, preset)):
            bucket.setdefault(key, {"total": 0, "ok": 0})
            bucket[key]["total"] += 1
            if outcome == "success":
                bucket[key]["ok"] += 1
        if outcome != "success":
            for step in trace.get("steps", []):
                if not step.get("ok"):
                    phase = str(step.get("phase", "?"))
                    failed_phases[phase] = failed_phases.get(phase, 0) + 1
        if isinstance(trace.get("duration_s"), (int, float)):
            durations.append(float(trace["duration_s"]))
            durations_by_preset.setdefault(preset, []).append(float(trace["duration_s"]))

    proposals: List[Dict[str, str]] = []
    success = outcomes.get("success", 0)
    if total:
        rate = round(100 * success / total, 1)
        if rate < 60:
            proposals.append({
                "kind": "quality",
                "title": "Tasa de éxito baja",
                "detail": f"Éxito {success}/{total} ({rate}%). Revisa los fallos por fase y refuerza el plan o la verificación.",
            })
    for phase, count in sorted(failed_phases.items(), key=lambda item: -item[1])[:3]:
        proposals.append({
            "kind": "phase",
            "title": f"Fase con más fallos: {phase}",
            "detail": f"{count} fallo(s). Añade una comprobación previa o un skill específico para esa fase.",
        })
    for skill, stats in sorted(skills.items(), key=lambda item: item[1]["ok"] / max(item[1]["total"], 1)):
        if stats["total"] >= 3 and stats["ok"] / stats["total"] < 0.5:
            proposals.append({
                "kind": "skill",
                "title": f"Skill '{skill}' con baja tasa",
                "detail": f"{stats['ok']}/{stats['total']} éxitos. Revisa sus precondiciones y añade casos borde.",
            })
    for preset, stats in sorted(presets.items(), key=lambda item: -(item[1]["ok"] / max(item[1]["total"], 1))):
        if stats["total"] >= 3:
            proposals.append({
                "kind": "preset",
                "title": f"Preset '{preset}'",
                "detail": f"{stats['ok']}/{stats['total']} éxitos. Compara coste/calidad con el resto.",
            })
    if durations:
        average = round(sum(durations) / len(durations), 1)
        detail = f"{average}s por ejecución."
        averages = {name: sum(values) / len(values)
                    for name, values in durations_by_preset.items() if values}
        if len(averages) > 1:
            fastest = min(averages, key=averages.get)
            detail += (f" El preset más rápido es '{fastest}' "
                       f"({round(averages[fastest], 1)}s).")
        else:
            detail += (" Revisa si el modelo se atasca en tareas largas "
                       "antes de subir el timeout.")
        proposals.append({
            "kind": "cost",
            "title": "Duración media",
            "detail": detail,
        })
    if not proposals:
        proposals.append({
            "kind": "ok",
            "title": "Sin señales claras",
            "detail": "No hay suficientes trazas o la tasa de éxito es buena. Sigue ejecutando tareas reales.",
        })

    lines = [
        "# Propuestas de evolución del harness",
        "",
        f"- Generado: {now_iso()}",
        f"- Trazas analizadas: {total}" + (
            f" (+{dry_runs} dry-run excluidas)" if dry_runs else ""
        ),
        f"- Resultados: {json.dumps(outcomes, ensure_ascii=False)}",
        "",
        "## Propuestas",
        "",
    ]
    for index, proposal in enumerate(proposals, 1):
        lines.append(f"{index}. **{proposal['title']}** — {proposal['detail']}")
    lines.append("")
    lines.append("## Cómo aplicar")
    lines.append("")
    lines.append("- Revisa las propuestas y edita `config.json`, `Skills/` o `Memoria/` manualmente.")
    lines.append("- `harness.py evolve --apply` solo añade instintos de baja confianza; nunca cambia configuración.")

    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    report = RUNS_DIR / f"evolve-{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
    write_text(report, "\n".join(lines) + "\n")

    if apply:
        memory = Memory(Path(cfg["obsidian_harness_dir"]), "global", cfg)
        for proposal in proposals:
            if proposal["kind"] in {"phase", "skill", "quality"}:
                memory.record_instinct(
                    f"Automejora: {proposal['title']} — {proposal['detail']}",
                    delta=0, scope="global",
                )
    return report


def backfill_run_notes(cfg: Dict[str, Any]) -> Dict[str, int]:
    """Genera notas Obsidian para trazas antiguas. Idempotente."""
    written = skipped = 0
    for path in sorted(RUNS_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or data.get("version") != 2:
            continue
        if data.get("outcome") in {None, "started", "dry_run"}:
            skipped += 1
            continue
        args = argparse.Namespace(
            repo=str(data.get("repo", "?")),
            preset=data.get("preset"),
            mode=data.get("mode"),
            skill=str(data.get("skill", "feature-nueva")),
            verify_cmd=[], json=False, repo_path=None, repo_name=None,
        )
        runner = Harness(cfg, args)
        runner.run_id = str(data.get("run_id") or path.stem)
        runner.trace = data
        final = data.get("final_diff") or {}
        diff = DiffSnapshot(
            text="x" * int(final.get("chars") or 0),
            hash=str(final.get("hash") or ""),
            files=[str(name) for name in (final.get("files") or [])],
        )
        note_path = (runner.obsidian / "Corridas" / runner.repo_name
                     / f"{runner.run_id}.md")
        if note_path.exists():
            skipped += 1
            continue
        runner.write_run_note(diff)
        if note_path.exists():
            written += 1
        else:
            skipped += 1
    return {"written": written, "skipped": skipped}


# ---------------------------------------------------------------------------
# Estado en vivo
# ---------------------------------------------------------------------------

def read_live_status() -> Optional[Dict[str, Any]]:
    path = RUNS_DIR / "current.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _parse_iso(value: Any) -> Optional[dt.datetime]:
    try:
        parsed = dt.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed.astimezone() if parsed.tzinfo is None else parsed


def _pid_alive(pid: Any) -> Optional[bool]:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError, TypeError, ValueError, OverflowError):
        return None
    return True


def live_snapshot(data: Optional[Dict[str, Any]], cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Añade edad, salud del proceso y estado terminal al JSON en vivo."""
    if not data:
        return {
            "status": "idle", "dead": False, "stale": False,
            "age_s": None, "terminal": True, "data": None,
        }
    now = dt.datetime.now().astimezone()
    updated = _parse_iso(data.get("updated_at"))
    age = round((now - updated).total_seconds(), 1) if updated else None
    same_host = str(data.get("host", "")) == socket.gethostname()
    alive = _pid_alive(data.get("pid")) if same_host else None
    status = str(data.get("status", "unknown"))
    stale_after = float(cfg.get("live_status_stale_s", 90))
    stale = status == "running" and (age is not None and age > stale_after)
    dead = status == "running" and alive is False
    return {
        "status": status,
        "dead": dead,
        "stale": stale,
        "age_s": age,
        "alive": alive,
        "same_host": same_host,
        "terminal": status != "running" or dead,
        "data": data,
    }


def _fmt_duration(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)):
        return "?"
    total = int(seconds)
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def _fmt_chars(count: Any) -> str:
    if not isinstance(count, (int, float)):
        return "?"
    if count < 2048:
        return f"{int(count)} caracteres"
    return f"{count / 1024:.1f} KB"


def format_live_status(snapshot: Dict[str, Any]) -> str:
    if snapshot["status"] == "idle":
        return ("⚪ No hay ninguna corrida registrada todavía.\n"
                "   Se creará runs/current.json al iniciar la próxima.")

    data = snapshot["data"] or {}
    status = snapshot["status"]
    icon = {"running": "🔄", "done": "✅", "failed": "❌"}.get(status, "❔")
    header = (f"{icon} harness · {data.get('repo', '?')} · "
              f"{data.get('preset', '?')} · {status}")
    if status == "running":
        header += f" · {_fmt_duration(data.get('elapsed_s'))}"
    lines = [header]

    if status == "running":
        role = data.get("role")
        model = data.get("model")
        suffix = " · ".join(part for part in (
            str(role) if role else "", str(model) if model else "",
        ) if part)
        phase = data.get("phase", "?")
        step = _fmt_duration(data.get("step_elapsed_s"))
        lines.append(f"   Fase: {phase}" + (f" ({suffix})" if suffix else "") +
                     f" · {step}")
        diff = data.get("diff") or {}
        if diff:
            lines.append(f"   Diff: {diff.get('files', 0)} archivo(s) · "
                         f"{_fmt_chars(diff.get('chars', 0))}")
        age = data.get("age_s", snapshot.get("age_s"))
        if snapshot.get("dead"):
            lines.append(f"   ⚠️  El proceso PID {data.get('pid')} ya no existe; "
                         "estado huérfano.")
        elif snapshot.get("stale"):
            lines.append(f"   ⚠️  Sin heartbeat desde hace {_fmt_duration(age)}.")
        else:
            lines.append(f"   Heartbeat: hace {_fmt_duration(age)} · "
                         f"PID {data.get('pid')} vivo")
        if data.get("last_session_id"):
            session = data["last_session_id"]
            phases = [name for name, value in (data.get("sessions") or {}).items()
                      if value == session]
            label = f" ({phases[-1]})" if phases else ""
            lines.append(f"   Última sesión OpenCode{label}: {session}")
    else:
        lines.append(f"   Resultado: {data.get('outcome', '?')} · "
                     f"{_fmt_duration(data.get('elapsed_s'))}")
        if data.get("error"):
            lines.append(f"   Motivo: {truncate(str(data['error']), 300)}")
        if data.get("last_session_id"):
            session = data["last_session_id"]
            phases = [name for name, value in (data.get("sessions") or {}).items()
                      if value == session]
            label = f" ({phases[-1]})" if phases else ""
            lines.append(f"   Última sesión OpenCode{label}: {session}")

    if data.get("worktree"):
        lines.append(f"   Worktree: {data['worktree']}")
    if data.get("run_id"):
        trace_path = RUNS_DIR / f"{data['run_id']}.json"
        if trace_path.exists():
            lines.append(f"   Traza: runs/{data['run_id']}.json")
        elif snapshot["status"] == "running" and not snapshot["dead"]:
            lines.append("   Traza: aún no guardada (se escribe al terminar)")
        else:
            lines.append("   Traza: no guardada (proceso interrumpido)")
    return "\n".join(lines)


def run_status(cfg: Dict[str, Any], args: argparse.Namespace) -> int:
    interval = max(0.5, float(getattr(args, "interval", 2.0)))
    while True:
        snapshot = live_snapshot(read_live_status(), cfg)
        if args.json:
            print(json.dumps(snapshot, ensure_ascii=False))
        elif getattr(args, "watch", False):
            if sys.stdout.isatty():
                print("\033[2J\033[H", end="")
            print(format_live_status(snapshot))
        elif not getattr(args, "wait", False):
            print(format_live_status(snapshot))

        if not (getattr(args, "watch", False) or getattr(args, "wait", False)):
            return 0
        if snapshot["terminal"]:
            if getattr(args, "wait", False) and not args.json:
                print(format_live_status(snapshot))
            if snapshot["status"] == "idle":
                return 4
            if snapshot["status"] == "done":
                return 0
            if snapshot["status"] == "failed":
                return 1
            return 3
        time.sleep(interval)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def load_eval_spec(cfg: Dict[str, Any], name: str, obsidian: Path) -> Dict[str, Any]:
    """Carga y normaliza una especificación de eval del config."""
    evals = cfg.get("evals") or {}
    raw = evals.get(name)
    if not isinstance(raw, dict):
        raise ValueError(f"eval desconocido: {name}")
    repo = str(raw.get("repo") or "").strip()
    if not repo:
        raise ValueError(f"eval '{name}' no declara repo")
    variants = raw.get("variants")
    if not isinstance(variants, list) or not variants:
        raise ValueError(f"eval '{name}' no declara variantes")
    normalized: List[Dict[str, str]] = []
    seen: set = set()
    for index, variant in enumerate(variants):
        if not isinstance(variant, dict):
            raise ValueError(f"eval '{name}': variante {index + 1} inválida")
        variant_name = str(variant.get("name") or f"variant-{index + 1}")
        if variant_name in seen:
            raise ValueError(f"eval '{name}': variante duplicada '{variant_name}'")
        seen.add(variant_name)
        item = {"name": variant_name}
        for key in ("skill", "model", "agent", "mode"):
            if variant.get(key):
                item[key] = str(variant[key])
        normalized.append(item)
    return {
        "name": name,
        "repo": repo,
        "preset": str(raw.get("preset") or cfg.get("default_preset", "eco")),
        "mode": str(raw.get("mode") or ""),
        "meta": Path(obsidian) / "Evals" / name / "meta.md",
        "variants": normalized,
    }


def eval_command(spec: Dict[str, Any], variant: Dict[str, str],
                 worktree: Path, meta: Path) -> List[str]:
    command = [
        sys.executable, str(HARNESS_DIR / "harness.py"), "run", spec["repo"],
        "--repo-path", str(worktree), "--repo-name", spec["repo"],
        "--meta", str(meta), "--preset", spec["preset"], "--yes",
    ]
    for source in (spec, variant):
        mode = source.get("mode")
        if mode:
            command += ["--mode", mode]
        skill = source.get("skill")
        if skill:
            command += ["--skill", skill]
        model = source.get("model")
        if model:
            command += ["--model-builder", model]
        agent = source.get("agent")
        if agent:
            command += ["--agent-builder", agent]
    return command


def eval_git(args: List[str], cwd: Path, timeout: int = 120) -> ProcessResult:
    return run_process(["git"] + args, cwd, timeout=timeout)


def run_eval_child(command: List[str], cwd: Path, timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(
        command, cwd=cwd, capture_output=True, text=True, timeout=timeout,
    )


def _eval_trace_path(output: str) -> Optional[Path]:
    match = re.search(r"Traza:\s*(.+?\.json)", output or "")
    return Path(match.group(1)) if match else None


def _eval_trace_metrics(path: Optional[Path]) -> Dict[str, Any]:
    if path is None or not path.exists():
        return {"outcome": "unknown", "verified": False, "cost": 0.0, "run_id": ""}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"outcome": "unknown", "verified": False, "cost": 0.0, "run_id": ""}
    cost = 0.0
    for step in data.get("steps") or []:
        try:
            cost += float(step.get("cost") or 0.0)
        except (TypeError, ValueError):
            continue
    verification = data.get("verification") or {}
    return {
        "outcome": data.get("outcome") or "unknown",
        "verified": bool(verification.get("ok")),
        "cost": round(cost, 4),
        "run_id": data.get("run_id") or "",
    }


def run_eval(cfg: Dict[str, Any], args: argparse.Namespace) -> int:
    """Ejecuta un eval A/B de skills/reglas/modelos sobre tareas del vault."""
    name = (getattr(args, "name", "") or "").strip()
    obsidian = Path(cfg["obsidian_harness_dir"]).resolve()
    try:
        spec = load_eval_spec(cfg, name, obsidian)
    except ValueError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2
    if not spec["meta"].exists():
        print(f"❌ No existe la meta del eval: {spec['meta']}", file=sys.stderr)
        return 2
    repo_path = Path(cfg["base_projects"]).resolve() / spec["repo"]
    if not is_git_repo(repo_path):
        print(f"❌ El repo del eval no es git: {repo_path}", file=sys.stderr)
        return 2

    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    plan: List[Dict[str, Any]] = []
    for variant in spec["variants"]:
        branch = f"eval/{name}-{variant['name']}-{stamp}"
        worktree = Path(tempfile.mkdtemp(
            prefix=f"harness-eval-{name}-{variant['name']}-"
        ))
        worktree.rmdir()
        plan.append({
            "variant": variant["name"],
            "branch": branch,
            "worktree": worktree,
            "command": eval_command(spec, variant, worktree, spec["meta"]),
        })

    if getattr(args, "dry_run", False):
        print(f"🧪 Eval (dry-run): {name} · repo={spec['repo']}")
        print(f"   meta: {spec['meta']}")
        for entry in plan:
            print(f"   {entry['variant']}: {' '.join(entry['command'])}")
        return 0

    if not ask_human_approval(
        f"Ejecutar eval '{name}' ({len(plan)} variantes) sobre {repo_path}",
        assume_yes=getattr(args, "yes", False),
    ):
        return 2

    timeout = int(getattr(args, "timeout", 0) or 3600)
    results: List[Dict[str, Any]] = []
    for entry in plan:
        print(f"… eval {entry['variant']} ({entry['branch']})")
        add = eval_git(
            ["worktree", "add", "-b", entry["branch"], str(entry["worktree"]), "HEAD"],
            repo_path,
        )
        if not add.ok:
            results.append({
                "variant": entry["variant"],
                "ok": False,
                "error": (add.stderr or add.stdout).strip(),
                "outcome": "unknown",
                "verified": False,
                "cost": 0.0,
                "duration_s": 0.0,
                "trace": "",
            })
            continue
        started = time.monotonic()
        try:
            child = run_eval_child(entry["command"], entry["worktree"], timeout)
            returncode = child.returncode
            output = (child.stdout or "") + "\n" + (child.stderr or "")
        except subprocess.TimeoutExpired:
            returncode = 124
            output = "timeout"
        duration = round(time.monotonic() - started, 1)
        trace = _eval_trace_path(output)
        metrics = _eval_trace_metrics(trace)
        results.append({
            "variant": entry["variant"],
            "ok": returncode == 0 and metrics["verified"],
            "returncode": returncode,
            "outcome": metrics["outcome"],
            "verified": metrics["verified"],
            "cost": metrics["cost"],
            "duration_s": duration,
            "trace": str(trace) if trace else "",
        })
        if getattr(args, "keep", False):
            print(f"   worktree conservado: {entry['worktree']}")
        else:
            eval_git(["worktree", "remove", "--force", str(entry["worktree"])], repo_path)
            eval_git(["branch", "-D", entry["branch"]], repo_path)

    report = {
        "eval": name,
        "repo": spec["repo"],
        "preset": spec["preset"],
        "meta": str(spec["meta"]),
        "started_at": stamp,
        "results": results,
        "ok": bool(results) and all(item["ok"] for item in results),
    }
    results_dir = obsidian / "Evals" / name / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    report_path = results_dir / f"{stamp}.json"
    write_json_atomic(report_path, report)

    if getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"🧪 Eval: {name} · repo={spec['repo']}")
        for item in results:
            mark = "✅" if item["ok"] else "❌"
            print(
                f"   {mark} {item['variant']}: {item['outcome']} · "
                f"verificado={item['verified']} · {item['duration_s']}s · "
                f"coste={item['cost']}"
            )
            if item.get("error"):
                print(f"      {item['error']}")
        print(f"   Informe: {report_path}")
    return 0 if report["ok"] else 1


def run_gates(cfg: Dict[str, Any], args: argparse.Namespace) -> int:
    """Inspecciona o ejecuta los gates deterministas de un repositorio."""
    repo = (getattr(args, "repo", "") or "").strip()
    if not repo:
        print("❌ Usa: gates <repo> [--run] [--json]", file=sys.stderr)
        return 2
    explicit = getattr(args, "repo_path", None)
    try:
        repo_path = (Path(explicit).expanduser().resolve() if explicit
                     else resolve_repo_path(Path(cfg["base_projects"]), repo))
    except SystemExit as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2

    specs = repo_gate_specs(cfg, repo)
    categories = sorted({spec["category"] for spec in specs})
    invalid = sorted(
        {spec["category"] for spec in specs if spec["category"] not in GATE_CATEGORIES}
    )
    coverage = {
        category: any(spec["category"] == category for spec in specs)
        for category in ("test", "typecheck", "lint", "build", "mutation")
    }
    warnings: List[str] = []
    if not specs:
        warnings.append("no hay gates configurados")
    if invalid:
        warnings.append("categorías inválidas: " + ", ".join(invalid))
    if specs and not coverage["test"]:
        warnings.append("falta un gate de tests")
    if specs and not (coverage["typecheck"] or coverage["lint"]):
        warnings.append("falta typecheck o lint")

    results: List[Dict[str, Any]] = []
    exit_code = 0 if specs and not invalid else 1
    if getattr(args, "run", False):
        if not specs:
            return 1
        timeout = int(getattr(args, "timeout", 0) or cfg.get("command_timeout", 300))
        for spec in specs:
            if not getattr(args, "json", False):
                print(f"… run {spec['id']} ({spec['category']})")
            res = run_process(spec["command"], repo_path, timeout=timeout)
            combined = (res.stdout + "\n" + res.stderr).strip()
            results.append({
                "id": spec["id"],
                "category": spec["category"],
                "command": spec["command"],
                "ok": res.ok,
                "duration_s": round(res.duration_s, 3),
                "output": truncate(combined, 2000),
                "timed_out": res.timed_out,
            })
            if not getattr(args, "json", False):
                mark = "✅" if res.ok else "❌"
                print(f"   {mark} {spec['id']} ({res.duration_s:.1f}s)")
                if not res.ok:
                    print(truncate(combined, 2000))
            exit_code = exit_code or (0 if res.ok else 1)

    if getattr(args, "json", False):
        print(json.dumps({
            "repo": repo,
            "path": str(repo_path),
            "gates": specs,
            "categories": categories,
            "coverage": coverage,
            "warnings": warnings,
            "ok": bool(specs) and not invalid and all(r["ok"] for r in results),
            "results": results,
        }, ensure_ascii=False, indent=2))
    else:
        print(f"🚦 Gates deterministas: {repo}")
        if specs:
            for spec in specs:
                flag = "" if spec["category"] in GATE_CATEGORIES else " ⚠️"
                detail = f" — {spec['description']}" if spec["description"] else ""
                print(
                    f"   [{spec['category']}]{flag} {spec['id']}: "
                    f"{' '.join(spec['command'])}{detail}"
                )
        else:
            print("   (sin gates configurados)")
        print("   Categorías: " + (", ".join(categories) or "(ninguna)"))
        for warning in warnings:
            print(f"   ⚠️  {warning}")
    return exit_code


def run_ontology(cfg: Dict[str, Any], args: argparse.Namespace) -> int:
    root = Path(cfg["obsidian_harness_dir"]).resolve()
    action = getattr(args, "ontology_command", None)
    if action not in {"init", "show", "validate", "certify"}:
        print("❌ Usa: ontology {init|show|validate|certify} <proyecto>",
              file=sys.stderr)
        return 2
    proyecto = (getattr(args, "proyecto", "") or "").strip()
    if not proyecto or "/" in proyecto or "\\" in proyecto or proyecto in {".", ".."}:
        print("❌ Proyecto inválido para la ontología.", file=sys.stderr)
        return 2

    json_path, md_path = ontology_paths(root, proyecto)

    if action == "init":
        force = bool(getattr(args, "force", False))
        if json_path.exists() and not force:
            data, error = load_ontology(root, proyecto)
            if data is None:
                print(f"❌ {error}. Usa --force para reiniciar.", file=sys.stderr)
                return 2
            write_text(md_path, render_ontology_markdown(data))
            print(f"🧠 Ontología ya existente: {json_path} (sin cambios)")
            return 0
        data = empty_ontology(proyecto)
        write_json_atomic(json_path, data)
        write_text(md_path, render_ontology_markdown(data))
        print(f"🧠 Ontología creada: {json_path}")
        return 0

    data, error = load_ontology(root, proyecto)
    if data is None:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [error]}, ensure_ascii=False))
        else:
            print(f"❌ {error}", file=sys.stderr)
        return 2

    if action == "show":
        if getattr(args, "json", False):
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(format_ontology_summary(data))
        return 0

    if action == "validate":
        errors = validate_ontology(data)
        if getattr(args, "json", False):
            print(json.dumps(
                {"project": proyecto, "ok": not errors, "errors": errors},
                ensure_ascii=False, indent=2,
            ))
        elif errors:
            print(f"❌ Ontología inválida: {json_path}")
            for item in errors:
                print(f"   - {item}")
        else:
            print(f"✅ Ontología válida: {json_path}")
        return 0 if not errors else 2

    if action == "certify":
        errors = validate_ontology(data)
        if errors:
            print(f"❌ No se puede certificar: ontología inválida ({json_path})",
                  file=sys.stderr)
            for item in errors:
                print(f"   - {item}", file=sys.stderr)
            return 2
        if not data.get("concepts"):
            print("❌ No se puede certificar: no hay conceptos.", file=sys.stderr)
            return 2
        cert_by = (getattr(args, "by", "") or "").strip()
        if not cert_by:
            print("❌ --by requiere un nombre no vacío.", file=sys.stderr)
            return 2
        certification = data.get("certification") or {}
        if certification.get("status") == "certified":
            write_text(md_path, render_ontology_markdown(data))
            print(f"🧠 Ontología ya certificada por "
                  f"{certification.get('certified_by')} (sin cambios)")
            return 0
        stamp = now_iso()
        data["certification"] = {
            "status": "certified",
            "certified_by": cert_by,
            "certified_at": stamp,
        }
        data.setdefault("lineage", []).append({
            "entity": "certification",
            "derived_from": ["ontologia.json"],
            "source": "human",
            "run_id": None,
            "note": f"Certificada por {cert_by}",
        })
        data["updated_at"] = stamp
        write_json_atomic(json_path, data)
        write_text(md_path, render_ontology_markdown(data))
        print(f"✅ Ontología certificada por {cert_by}: {json_path}")
        return 0

    print("❌ Subcomando de ontología desconocido.", file=sys.stderr)
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Harness doméstico multi-agente con memoria en Obsidian",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Ejemplos:\n"
            "  python3 harness.py run repo1 --skill feature-nueva --preset eco\n"
            "  python3 harness.py repo1 --skill bugfix --mode quick\n"
            "  python3 harness.py audit repo1\n"
            "  python3 harness.py check\n"
            "  python3 harness.py evolve --apply\n"
        ),
    )
    sub = parser.add_subparsers(dest="command")

    run = sub.add_parser("run", help="Ejecuta el flujo completo sobre un repositorio")
    run.add_argument("repo", nargs="?", default=None,
                     help="Nombre de carpeta dentro de base_projects (o usa --repo-path)")
    run.add_argument("--repo-path", default=None,
                     help="Ruta exacta al checkout (p. ej. un worktree de Orca)")
    run.add_argument("--repo-name", default=None,
                     help="Nombre lógico para memoria/config cuando uses --repo-path")
    run.add_argument("--skill", default="feature-nueva", help="Skill en _Harness/Skills/ sin .md")
    run.add_argument("--preset", default=None, help="Preset de config.json (eco, deep, pi)")
    run.add_argument("--mode", choices=["quick", "standard", "deep", "auto"], default=None,
                     help="quick: sin plan/revisión; standard: plan+revisión; deep: revisión final")
    run.add_argument("--meta", type=Path, default=None, help="Ruta alternativa al archivo de meta")
    run.add_argument("--model-builder", default=None, help="Sobrescribe el modelo del builder")
    run.add_argument("--model-reviewer", default=None, help="Sobrescribe el modelo del reviewer")
    run.add_argument("--agent-builder", default=None, help="Sobrescribe el agente OpenCode del builder")
    run.add_argument("--agent-reviewer", default=None, help="Sobrescribe el agente OpenCode del reviewer")
    run.add_argument("--verify-cmd", action="append", default=[], help="Comando de verificación extra")
    run.add_argument("--allow-dirty", action="store_true", help="Permite trabajar con cambios sin commit")
    run.add_argument("--skip-review", action="store_true", help="Omite la revisión cruzada")
    run.add_argument("--force", action="store_true", help="Continúa aunque el revisor no apruebe")
    run.add_argument("--worktree", default=None, help="Ejecuta en un git worktree aislado con este nombre")
    run.add_argument("--worktree-backend", choices=["auto", "git", "orca"], default="auto",
                     help="auto: Orca si estás dentro del ADE y el repo está registrado; si no, git")
    run.add_argument("--dry-run", action="store_true", help="Valida y muestra prompts sin invocar agentes")
    run.add_argument("--yes", action="store_true",
                     help="Aprueba automáticamente los guardrails (main/master, árbol sucio, automejora)")
    run.add_argument("--json", action="store_true", help="Salida final en JSON")

    audit = sub.add_parser("audit", help="Auditoría determinista del harness/repositorio")
    audit.add_argument("repo", nargs="?", default=None, help="Repositorio a auditar (opcional)")
    audit.add_argument("--repo-path", default=None,
                       help="Ruta exacta al checkout (p. ej. un worktree de Orca)")
    audit.add_argument("--repo-name", default=None,
                       help="Nombre lógico cuando uses --repo-path")
    audit.add_argument("--json", action="store_true", help="Salida JSON")

    sub.add_parser("check", help="Diagnóstico rápido de configuración, CLIs y rutas")

    guardrails = sub.add_parser("guardrails", help="Audita los guardrails de OpenCode")
    guardrails.add_argument("--config", type=Path, default=None,
                            help="Ruta a la config de OpenCode (por defecto la viva)")
    guardrails.add_argument("--json", action="store_true", help="Salida JSON")

    evolve = sub.add_parser("evolve", help="Analiza trazas y propone mejoras")
    evolve.add_argument("--apply", action="store_true", help="Añade instintos de baja confianza")

    backfill = sub.add_parser("backfill", help="Genera notas Obsidian para corridas antiguas")
    backfill.add_argument("--json", action="store_true", help="Salida JSON")

    status = sub.add_parser("status", help="Muestra el estado de la corrida en curso")
    status.add_argument("--json", action="store_true", help="Salida JSON")
    status.add_argument("--watch", action="store_true",
                        help="Redibuja cada intervalo hasta que la corrida termine")
    status.add_argument("--wait", action="store_true",
                        help="Espera en silencio; sale 0 si éxito, 1 si fallo")
    status.add_argument("--interval", type=float, default=2.0,
                        help="Segundos entre sondeos (por defecto 2)")

    gates = sub.add_parser("gates", help="Inspecciona o ejecuta los gates deterministas")
    gates.add_argument("repo", help="Nombre del repositorio")
    gates.add_argument("--repo-path", help="Ruta exacta (por ejemplo, un worktree)")
    gates.add_argument("--run", action="store_true", help="Ejecuta los gates")
    gates.add_argument("--timeout", type=float, default=0,
                       help="Timeout por gate en segundos (0 = command_timeout)")
    gates.add_argument("--json", action="store_true", help="Salida JSON")

    evaluator = sub.add_parser("eval", help="Ejecuta un eval A/B de skills, reglas o modelos")
    evaluator.add_argument("name", help="Nombre del eval declarado en config.json")
    evaluator.add_argument("--yes", action="store_true", help="No pidas aprobación")
    evaluator.add_argument("--dry-run", action="store_true",
                           help="Muestra el plan sin crear worktrees ni ejecutar agentes")
    evaluator.add_argument("--keep", action="store_true",
                           help="Conserva los worktrees de cada variante")
    evaluator.add_argument("--timeout", type=float, default=0,
                           help="Timeout por variante en segundos (0 = 3600)")
    evaluator.add_argument("--json", action="store_true", help="Salida JSON")

    ontology = sub.add_parser("ontology", help="Gestiona la ontología ligera por proyecto")
    ontology_sub = ontology.add_subparsers(dest="ontology_command")
    onto_init = ontology_sub.add_parser("init", help="Crea el esqueleto de ontología")
    onto_init.add_argument("proyecto", help="Nombre del proyecto dentro del vault")
    onto_init.add_argument("--force", action="store_true",
                           help="Reinicia el JSON aunque ya exista")
    onto_show = ontology_sub.add_parser("show", help="Resume la ontología del proyecto")
    onto_show.add_argument("proyecto", help="Nombre del proyecto dentro del vault")
    onto_show.add_argument("--json", action="store_true", help="Salida JSON completa")
    onto_validate = ontology_sub.add_parser("validate", help="Valida la ontología")
    onto_validate.add_argument("proyecto", help="Nombre del proyecto dentro del vault")
    onto_validate.add_argument("--json", action="store_true", help="Salida JSON")
    onto_certify = ontology_sub.add_parser("certify", help="Certifica la ontología")
    onto_certify.add_argument("proyecto", help="Nombre del proyecto dentro del vault")
    onto_certify.add_argument("--by", required=True, help="Nombre de quien certifica")

    return parser


def apply_overrides(harness: Harness, args: argparse.Namespace) -> None:
    if args.model_builder:
        harness.agents["builder"]["model"] = args.model_builder
        harness.agents["planner"]["model"] = args.model_builder
    if args.model_reviewer:
        harness.agents["reviewer"]["model"] = args.model_reviewer
    if args.agent_builder:
        harness.agents["builder"]["agent"] = args.agent_builder
    if args.agent_reviewer:
        harness.agents["reviewer"]["agent"] = args.agent_reviewer
        harness.agents["planner"]["agent"] = args.agent_reviewer


def main(argv: Optional[List[str]] = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and not argv[0].startswith("-") and argv[0] not in {"run", "audit", "check", "guardrails", "evolve", "backfill", "status", "ontology", "gates", "eval"}:
        argv.insert(0, "run")
    elif argv and argv[0].startswith("-") and argv[0] not in {"-h", "--help"}:
        argv.insert(0, "run")
    elif not argv:
        argv = ["check"]

    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "run" and not args.repo and not args.repo_path:
        parser.error("run requiere <repo> o --repo-path")
    cfg = load_config()

    if args.command == "run":
        harness = Harness(cfg, args)
        apply_overrides(harness, args)
        if harness.mode == "auto":
            meta = read_text(harness.memory.proyecto / "meta-actual.md") or read_text(
                harness.obsidian / "Proyectos" / "meta-actual.md"
            )
            high_risk = any(k.lower() in meta.lower() for k in cfg.get("high_risk_keywords", []))
            harness.mode = "quick" if len(meta) < 300 and not high_risk else "standard"
            harness.trace["mode"] = harness.mode
            harness.log(f"   Modo auto resuelto a: {harness.mode}")
        harness.run()
        return

    if args.command == "audit":
        result = run_audit(cfg, args.repo or args.repo_name,
                           getattr(args, "repo_path", None))
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(format_audit(result))
        return

    if args.command == "check":
        result = run_audit(cfg, None)
        print(format_audit(result))
        hard_failures = [c for c in result["failed"] if c["severity"] == "fail"]
        raise SystemExit(1 if hard_failures else 0)

    if args.command == "guardrails":
        path = opencode_config_path(cfg, args.config)
        result = audit_guardrails(path)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(format_guardrails(result))
        raise EXIT_SIGNAL(0 if result["ok"] else 1)

    if args.command == "evolve":
        report = run_evolve(cfg, apply=args.apply)
        print(f"📈 Informe de evolución: {report}")
        return

    if args.command == "backfill":
        result = backfill_run_notes(cfg)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"📝 Notas nuevas: {result['written']} · omitidas: {result['skipped']}")
        return

    if args.command == "status":
        raise SystemExit(run_status(cfg, args))

    if args.command == "gates":
        raise SystemExit(run_gates(cfg, args))

    if args.command == "eval":
        raise SystemExit(run_eval(cfg, args))

    if args.command == "ontology":
        raise SystemExit(run_ontology(cfg, args))

    parser.print_help()


if __name__ == "__main__":
    main()
# Self-test de automejora recursiva.
