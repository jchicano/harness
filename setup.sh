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
GLOBAL_GUARDRAIL="$HOME/.config/opencode/opencode.json"
if [ -f "$GUARDRAIL" ]; then
  echo "· Ya existe $GUARDRAIL; se intentará fusionar sin sobrescribir."
fi
if [ -f "$GLOBAL_GUARDRAIL" ]; then
  echo "· Ya existe $GLOBAL_GUARDRAIL; se intentará fusionar sin sobrescribir."
fi

python3 - "$GUARDRAIL" "$GLOBAL_GUARDRAIL" <<'PY'
import json
import sys
from pathlib import Path

project_path = Path(sys.argv[1]).expanduser()
global_path = Path(sys.argv[2]).expanduser()
wanted_policies = [
    {"action": "tool.use", "resource": "shell:git push *", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:git push --force *", "effect": "deny"},
    # Variantes que evitan el patrón literal `git push` (p. ej. git -C <repo> push).
    {"action": "tool.use", "resource": "shell:git -C * push *", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:git -C* push*", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:git -c * push *", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:git --git-dir * push *", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:git --git-dir=* push *", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:git reset --hard *", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:rm -rf *", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:rm -fr *", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:chmod -R 777 *", "effect": "deny"},
    {"action": "tool.use", "resource": "read:*.env", "effect": "deny"},
    {"action": "tool.use", "resource": "read:*.env.*", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:cat *.env*", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:grep * .env*", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:head *.env*", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:tail *.env*", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:less *.env*", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:more *.env*", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:source *.env*", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:sed * .env*", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:awk * .env*", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:cp *.env* *", "effect": "deny"},
    {"action": "tool.use", "resource": "shell:mv *.env* *", "effect": "deny"},
]

wanted_agents = {
    "harness-builder": {
        "description": "Constructor del harness. Edita, pero no hace push ni borrados peligrosos.",
        "mode": "primary",
        "system": (
            "Eres el agente constructor de un harness autónomo. Trabaja solo dentro del "
            "repositorio. No hagas commit ni push. No leas .env, claves privadas ni "
            "credenciales. No desactives tests. No ejecutes rm -rf, git reset --hard ni "
            "git push. Si necesitas un secreto, pide ayuda humana."
        ),
        "permissions": [
            {"action": "edit", "resource": "*", "effect": "allow"},
            {"action": "read", "resource": "*", "effect": "allow"},
            {"action": "shell", "resource": "*", "effect": "allow"},
        ],
    },
    "harness-planner": {
        "description": "Planificador de solo lectura.",
        "mode": "primary",
        "system": (
            "Eres el planificador del harness. No modifiques archivos. Explora, analiza "
            "y devuelve un plan concreto y verificable."
        ),
        "permissions": [
            {"action": "edit", "resource": "*", "effect": "deny"},
            {"action": "read", "resource": "*", "effect": "allow"},
            {"action": "shell", "resource": "*", "effect": "allow"},
        ],
    },
    "harness-reviewer": {
        "description": "Revisor independiente de solo lectura.",
        "mode": "primary",
        "system": (
            "Eres el revisor independiente del harness. No modifiques archivos. Revisa "
            "el diff exacto y devuelve el JSON de veredicto solicitado. Si hay dudas, "
            "usa CHANGES_REQUESTED."
        ),
        "permissions": [
            {"action": "edit", "resource": "*", "effect": "deny"},
            {"action": "read", "resource": "*", "effect": "allow"},
            {"action": "shell", "resource": "*", "effect": "allow"},
        ],
    },
}

def merge(path: Path, include_agents: bool) -> None:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            print(f"⚠️  {path} no es JSON válido (¿JSONC?). No se modifica; fusiona a mano.")
            return
    else:
        data = {"$schema": "https://opencode.ai/config.json"}

    if not isinstance(data, dict):
        print(f"⚠️  {path} no contiene un objeto JSON. No se modifica.")
        return

    policies = data.setdefault("policies", [])
    if not isinstance(policies, list):
        policies = []
        data["policies"] = policies
    existing = {(p.get("action"), p.get("resource")) for p in policies
                if isinstance(p, dict)}
    for policy in wanted_policies:
        if (policy["action"], policy["resource"]) not in existing:
            policies.append(policy)

    if include_agents:
        agents = data.setdefault("agents", {})
        if not isinstance(agents, dict):
            agents = {}
            data["agents"] = agents
        for name, definition in wanted_agents.items():
            agents.setdefault(name, definition)

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    scope = "proyecto + agentes" if include_agents else "global"
    print(f"✅ Guardrails OpenCode ({scope}) en {path}")


merge(project_path, include_agents=True)
merge(global_path, include_agents=False)
PY

chmod +x "$HARNESS_DIR/harness.py" 2>/dev/null || true

echo
echo "✅ Estructura lista."
echo "Siguiente paso:"
echo "  1) python3 $HARNESS_DIR/harness.py check"
echo "  2) python3 $HARNESS_DIR/harness.py audit"
echo "  3) Crea la meta de tu repo en $OBSIDIAN/Proyectos/<repo>/meta-actual.md"
echo "  4) python3 $HARNESS_DIR/harness.py <repo> --skill feature-nueva --preset eco"
