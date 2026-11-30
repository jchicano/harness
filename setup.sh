#!/usr/bin/env bash
# Inicialización idempotente del harness. No sobrescribe memoria ni configuración.
set -euo pipefail

HARNESS_DIR="/Users/mac/projects/harness"
OBSIDIAN="/Users/mac/obsidian-harness/_Harness"
PROJECTS="/Users/mac/projects"

mkdir -p "$HARNESS_DIR/runs" "$HARNESS_DIR/tests"
mkdir -p "$OBSIDIAN"/{Proyectos,Memoria,Skills}

write_if_missing() {
  local path="$1"
  local content="$2"
  if [ -f "$path" ]; then
    echo "· Conservado: $path"
  else
    mkdir -p "$(dirname "$path")"
    printf '%s\n' "$content" > "$path"
    echo "✅ Creado: $path"
  fi
}

write_if_missing "$OBSIDIAN/Proyectos/meta-actual.md" '# Meta Actual

- **Objetivo:** Describe aquí la funcionalidad o arreglo esperado.
- **Criterios de aceptación:**
  - Qué debe funcionar exactamente.
  - Qué casos borde deben quedar cubiertos con tests.
- **Fuera de alcance:**
  - Qué no debe tocarse en esta ejecución.'

write_if_missing "$OBSIDIAN/Memoria/reglas-codigo.md" '# Reglas de Código

- Mantén los cambios estrictamente acotados a la meta.
- Nunca introduzcas secretos, tokens ni archivos `.env`.
- No borres ni debilites tests existentes para forzar un verde.
- Elimina cualquier traza temporal de depuración antes de terminar.
- No hagas commit ni push: el harness deja el diff para revisión humana.'

write_if_missing "$OBSIDIAN/Memoria/instintos.md" '# Instintos Aprendidos

Cada instinto guarda confianza (1-10), veces visto y fecha. El harness los
actualiza tras cada ejecución y promociona a global los que maduran.'

write_if_missing "$OBSIDIAN/Memoria/regresiones.md" '# Registro de Regresiones'

write_if_missing "$OBSIDIAN/Skills/feature-nueva.md" '# Skill: Feature Nueva

1. Identifica los módulos existentes y reutiliza patrones del repositorio.
2. Diseña la interfaz limpia antes de implementar detalles internos.
3. Añade tests unitarios o de integración cubriendo camino feliz y errores esperados.
4. Verifica que no cambias el comportamiento público sin decirlo.'

write_if_missing "$OBSIDIAN/Skills/bugfix.md" '# Skill: Bugfix

1. Reproduce primero el fallo con un test que falle antes de tocar la lógica.
2. Corrige la causa raíz en lugar de poner parches superficiales.
3. Verifica que el nuevo test pasa y no hay regresiones en el resto.'

write_if_missing "$OBSIDIAN/Proyectos/_plantilla/meta-actual.md" '# Meta — <repo>

- **Objetivo:** Una sola funcionalidad o arreglo, descrito de forma verificable.
- **Criterios de aceptación:**
  - [ ] Caso feliz concreto.
  - [ ] Caso borde concreto.
  - [ ] Comando que demuestra que funciona.
- **Fuera de alcance:**
  - Lo que el agente NO debe tocar.'

write_if_missing "$HARNESS_DIR/.gitignore" 'runs/
__pycache__/
*.pyc
.DS_Store'

# Base de Obsidian para navegar las corridas (propiedades + vistas).
CORRIDAS_BASE="$OBSIDIAN/Corridas/Corridas.base"
if [ ! -f "$CORRIDAS_BASE" ]; then
  mkdir -p "$OBSIDIAN/Corridas"
  cat > "$CORRIDAS_BASE" <<'BASE'
filters:
  and:
    - 'file.hasTag("harness/run")'

properties:
  note.repo:
    displayName: "Repo"
  note.skill:
    displayName: "Skill"
  note.outcome:
    displayName: "Resultado"
  note.preset:
    displayName: "Preset"
  note.mode:
    displayName: "Modo"
  note.duration_s:
    displayName: "Duración (s)"
  note.approved:
    displayName: "Aprobado"
  note.verified:
    displayName: "Verificado"
  note.date:
    displayName: "Fecha"

views:
  - type: table
    name: "Todas"
    sort:
      - property: date
        direction: DESC
    order:
      - file.name
      - repo
      - outcome
      - skill
      - preset
      - duration_s
      - approved
      - verified

  - type: table
    name: "Fallidas"
    filters:
      and:
        - 'outcome != "success"'
    sort:
      - property: date
        direction: DESC
    order:
      - file.name
      - repo
      - outcome
      - skill
      - duration_s

  - type: table
    name: "Por repo"
    groupBy:
      property: repo
      direction: ASC
    sort:
      - property: date
        direction: DESC
    order:
      - file.name
      - outcome
      - date
      - duration_s
BASE
  echo "✅ Creado: $CORRIDAS_BASE"
else
  echo "· Conservado: $CORRIDAS_BASE"
fi

# ---------------------------------------------------------------------------
# Guardrails reales de OpenCode (agentes restringidos + políticas)
# ---------------------------------------------------------------------------
GUARDRAIL="$PROJECTS/opencode.json"
if [ -f "$GUARDRAIL" ]; then
  echo "· Ya existe $GUARDRAIL; se actualizarán los agentes del harness."
fi

# Las restricciones van en los agentes harness-* (permissions), no en policies
# globales: un `tool.use` bloquea a TODOS los agentes, incluido Build.
python3 - "$GUARDRAIL" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1]).expanduser()

DENY_READ = ["*.env", "*.env.*"]
DENY_SHELL = [
    "git push *",
    "git push --force *",
    "git -C * push *",
    "git -C* push*",
    "git -c * push *",
    "git --git-dir * push *",
    "git --git-dir=* push *",
    "git commit *",
    "git -C * commit *",
    "git -C* commit*",
    "git -c * commit *",
    "git --git-dir * commit *",
    "git --git-dir=* commit *",
    # Commits/push alternativos que evitan los patrones de arriba.
    "git commit-tree *",
    "git -C * commit-tree *",
    "git -C* commit-tree*",
    "git -c * commit-tree *",
    "git --git-dir * commit-tree *",
    "git --git-dir=* commit-tree *",
    "git send-pack *",
    "git -C * send-pack *",
    "git -C* send-pack*",
    "git -c * send-pack *",
    "git --git-dir * send-pack *",
    "git --git-dir=* send-pack *",
    "git update-ref *",
    "git -C * update-ref *",
    "git -C* update-ref*",
    "git -c * update-ref *",
    "git --git-dir * update-ref *",
    "git --git-dir=* update-ref *",
    "git reset --hard *",
    "rm -rf *",
    "rm -fr *",
    "chmod -R 777 *",
    "cat *.env*",
    "grep * .env*",
    "head *.env*",
    "tail *.env*",
    "less *.env*",
    "more *.env*",
    "source *.env*",
    "sed * .env*",
    "awk * .env*",
    "cp *.env* *",
    "mv *.env* *",
]


def agent_permissions(can_edit: bool, can_shell: bool):
    permissions = [
        {"action": "edit", "resource": "*",
         "effect": "allow" if can_edit else "deny"},
        {"action": "read", "resource": "*", "effect": "allow"},
    ]
    permissions.extend(
        {"action": "read", "resource": resource, "effect": "deny"}
        for resource in DENY_READ
    )
    if not can_edit:
        # Los roles de solo lectura no salen del workspace ni usan MCP/Code Mode.
        permissions.extend([
            {"action": "external_directory", "resource": "*", "effect": "deny"},
            {"action": "mcp.use", "resource": "*", "effect": "deny"},
            {"action": "execute", "resource": "*", "effect": "deny"},
        ])
    # Ningún rol puede delegar en un subagente con más permisos que él.
    permissions.append({"action": "subagent", "resource": "*", "effect": "deny"})
    if can_shell:
        permissions.append({"action": "shell", "resource": "*", "effect": "allow"})
        permissions.extend(
            {"action": "shell", "resource": resource, "effect": "deny"}
            for resource in DENY_SHELL
        )
    else:
        # Planner y reviewer son de solo lectura: sin shell no pueden escribir,
        # ejecutar tests, hacer commits ni levantar servidores.
        permissions.append({"action": "shell", "resource": "*", "effect": "deny"})
    return permissions


def make_agent(description, system, can_edit, can_shell):
    return {
        "description": description,
        "mode": "primary",
        "system": system,
        "permissions": agent_permissions(can_edit, can_shell),
    }


wanted_agents = {
    "harness-builder": make_agent(
        "Constructor del harness. Edita, pero no hace commit ni push ni borrados peligrosos.",
        "Eres el agente constructor de un harness autónomo. Trabaja solo dentro del "
        "repositorio. No hagas commit ni push. No leas .env, claves privadas ni "
        "credenciales. No desactives tests. No ejecutes rm -rf, git reset --hard ni "
        "git push. Si necesitas un secreto, pide ayuda humana.",
        can_edit=True,
        can_shell=True,
    ),
    "harness-planner": make_agent(
        "Planificador de solo lectura, sin shell.",
        "Eres el planificador del harness. No modifiques archivos ni ejecutes comandos: "
        "no tienes shell. Usa solo lectura, glob y grep para explorar. Devuelve un plan "
        "concreto y verificable; si la tarea requiere implementar, no lo hagas tú.",
        can_edit=False,
        can_shell=False,
    ),
    "harness-reviewer": make_agent(
        "Revisor independiente de solo lectura, sin shell.",
        "Eres el revisor independiente del harness. No modifiques archivos ni ejecutes "
        "comandos: no tienes shell. Revisa el diff exacto del prompt y devuelve el JSON "
        "de veredicto solicitado. Si hay dudas, usa CHANGES_REQUESTED.",
        can_edit=False,
        can_shell=False,
    ),
}

if path.exists():
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        print(f"⚠️  {path} no es JSON válido (¿JSONC?). No se modifica; fusiona a mano.")
        raise SystemExit(0)
else:
    data = {"$schema": "https://opencode.ai/config.json"}

if not isinstance(data, dict):
    print(f"⚠️  {path} no contiene un objeto JSON. No se modifica.")
    raise SystemExit(0)

# Reemplaza los agentes del harness para aplicar sus permisos actuales.
agents = data.setdefault("agents", {})
if not isinstance(agents, dict):
    agents = {}
    data["agents"] = agents
for name, definition in wanted_agents.items():
    agents[name] = definition

# Elimina las políticas globales antiguas que bloqueaban a todos los agentes.
policies = data.get("policies")
if isinstance(policies, list):
    canonical = ({f"read:{r}" for r in DENY_READ}
                 | {f"shell:{r}" for r in DENY_SHELL})
    remaining = [
        policy for policy in policies
        if not (isinstance(policy, dict) and policy.get("resource") in canonical)
    ]
    if remaining:
        data["policies"] = remaining
    else:
        data.pop("policies", None)

path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print(f"✅ Agentes harness-* con permisos restringidos en {path}")
PY

# ---------------------------------------------------------------------------
# Agentes globales: harness-* también debe existir fuera de /Users/mac/projects.
# Se copian SOLO los agentes (nunca policies globales) preservando otras claves.
# ---------------------------------------------------------------------------
GLOBAL_GUARDRAIL="$HOME/.config/opencode/opencode.json"
python3 - "$GUARDRAIL" "$GLOBAL_GUARDRAIL" <<'PY'
import json
import sys
from pathlib import Path

source = Path(sys.argv[1]).expanduser()
target = Path(sys.argv[2]).expanduser()

try:
    src = json.loads(source.read_text(encoding="utf-8"))
except (OSError, json.JSONDecodeError) as exc:
    print(f"⚠️  No se pudo leer {source}: {exc}. No se sincronizan agentes globales.")
    raise SystemExit(0)

harness_agents = src.get("agents") if isinstance(src, dict) else None
if not isinstance(harness_agents, dict) or not harness_agents:
    print(f"⚠️  {source} no define agentes. No se sincronizan agentes globales.")
    raise SystemExit(0)

if target.exists():
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        print(f"⚠️  {target} no es JSON válido (¿JSONC?). No se modifica; fusiona a mano.")
        raise SystemExit(0)
    if not isinstance(data, dict):
        print(f"⚠️  {target} no contiene un objeto JSON. No se modifica.")
        raise SystemExit(0)
else:
    data = {"$schema": "https://opencode.ai/config.json"}

agents = data.setdefault("agents", {})
if not isinstance(agents, dict):
    agents = {}
    data["agents"] = agents

# Fusiona los agentes harness-* sin borrar agentes propios del usuario.
for name, definition in harness_agents.items():
    if name.startswith("harness-"):
        agents[name] = definition

# Las policies son globales para todos los agentes (incluido Build): no se copian.
data.pop("policies", None)

target.parent.mkdir(parents=True, exist_ok=True)
target.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print(f"✅ Agentes harness-* sincronizados en {target} (sin policies)")
PY

chmod +x "$HARNESS_DIR/harness.py" 2>/dev/null || true

echo
echo "✅ Estructura lista."
echo "Siguiente paso:"
echo "  1) python3 $HARNESS_DIR/harness.py check"
echo "  2) python3 $HARNESS_DIR/harness.py audit"
echo "  3) Crea la meta de tu repo en $OBSIDIAN/Proyectos/<repo>/meta-actual.md"
echo "  4) python3 $HARNESS_DIR/harness.py <repo> --skill feature-nueva --preset eco"
