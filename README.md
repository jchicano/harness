# Harness doméstico multi-agente

Orquestador en Python para ejecutar tareas de desarrollo con agentes de IA
(OpenCode por defecto), memoria en Markdown dentro de Obsidian, revisión
cruzada obligatoria y verificación determinista.

La idea es sencilla: tú escribes **una meta verificable** en Obsidian, el
harness lanza un planificador, un constructor y un revisor independiente, y
solo declara éxito si el diff pasa la revisión **y** los comandos de
verificación. Nada de "el agente dijo que terminó".

---

## Requisitos

- macOS (probado en macOS con zsh).
- Python 3.9+ (solo biblioteca estándar).
- `git` para el repositorio objetivo.
- [OpenCode](https://opencode.ai) instalado y autenticado (`opencode` en el PATH).
- Opcional: `pi` si quieres usar el preset `pi`.

Comprueba el entorno:

```bash
python3 /Users/mac/projects/harness/harness.py check
```

---

## Puesta en marcha

```bash
# 1. Crea la estructura de Obsidian, runs/, tests/ y los guardrails de OpenCode.
bash /Users/mac/projects/harness/setup.sh

# 2. Diagnóstico determinista.
python3 /Users/mac/projects/harness/harness.py check

# 3. Auditoría de un repositorio concreto.
python3 /Users/mac/projects/harness/harness.py audit mi-repo
```

`setup.sh` es **idempotente**: no sobrescribe memoria, reglas, skills ni
configuración existente. Solo crea lo que falta y fusiona los guardrails de
OpenCode en `/Users/mac/projects/opencode.json`. Además copia los agentes
`harness-*` a `~/.config/opencode/opencode.json` (sin `policies` globales)
para que existan también cuando ejecutes con `--repo-path` fuera de
`/Users/mac/projects`.

---

## Escribir una meta

La meta es el contrato de la ejecución. Vive en:

```text
/Users/mac/obsidian-harness/_Harness/Proyectos/<repo>/meta-actual.md
```

Si no existe la meta del proyecto, se usa la global
(`Proyectos/meta-actual.md`), pero el harness avisa: mezclar metas entre
repos contamina el contexto. Plantilla recomendada:

```markdown
# Meta — mi-repo

- **Objetivo:** Una sola funcionalidad o arreglo, descrito de forma verificable.
- **Criterios de aceptación:**
  - Caso feliz concreto.
  - Caso borde concreto.
  - Comando que demuestra que funciona.
- **Fuera de alcance:**
  - Lo que el agente NO debe tocar.
```

---

## Ejecutar una tarea

```bash
# Flujo estándar: plan -> implementación -> revisión -> verificación.
python3 harness.py run mi-repo --skill feature-nueva --preset eco

# Modo rápido: sin plan ni revisión (solo para cambios triviales).
python3 harness.py mi-repo --skill bugfix --mode quick

# Modo profundo: revisión final extra tras la verificación.
python3 harness.py mi-repo --skill feature-nueva --mode deep

# Ver qué haría sin invocar agentes ni tocar archivos.
python3 harness.py mi-repo --dry-run

# Forzar la aprobación de guardrails (main/master, árbol sucio, automejora).
python3 harness.py mi-repo --yes

# Ver la corrida en curso, refrescarla o esperar a que termine.
python3 harness.py status
python3 harness.py status --watch
python3 harness.py status --wait
```

### Flags útiles

| Flag | Efecto |
| :--- | :--- |
| `--skill <nombre>` | Skill de `_Harness/Skills/<nombre>.md` (o `Proyectos/<repo>/Skills/`). |
| `--preset base\|eco\|deep\|pi` | Selecciona modelos/CLIs del preset. |
| `--mode quick\|standard\|deep\|auto` | `auto` elige `quick` si la meta es corta y no es de alto riesgo. |
| `--meta <ruta>` | Usa una meta alternativa. |
| `--model-builder` / `--model-reviewer` | Sobrescribe el modelo de cada rol. |
| `--agent-builder` / `--agent-reviewer` | Sobrescribe el agente de OpenCode. En modo estricto no puede romper la separación de roles (ver abajo). |
| `--verify-cmd "<comando>"` | Añade un comando de verificación extra (repetible). |
| `--allow-dirty` | Permite trabajar con cambios sin commit (el diff los incluirá). |
| `--skip-review` | Omite la revisión cruzada (no recomendado). |
| `--force` | Continúa aunque el revisor rechace (queda marcado en la traza). |
| `--worktree <nombre>` | Ejecuta en un worktree aislado con rama propia. |
| `--worktree-backend auto\|git\|orca` | `auto` usa Orca si estás dentro del ADE y el repo está registrado; si no, git. |
| `--repo-path <ruta>` | Ejecuta sobre un checkout exacto (p. ej. un worktree de Orca) fuera de `base_projects`. |
| `--repo-name <nombre>` | Nombre lógico para memoria/config al usar `--repo-path`. |
| `--yes` | Aprueba automáticamente los guardrails (main/master, árbol sucio, automejora). |
| `--dry-run` | Valida configuración y muestra comandos sin ejecutar agentes. |
| `--json` | Salida final en JSON (útil para scripts). |

### Modos, presets y garantías

| Modo / preset | Agentes que intervienen | Garantía real |
| :--- | :--- | :--- |
| `quick` | Solo `harness-builder`. | No hay plan ni revisión; el diff y la verificación determinista siguen siendo obligatorios. |
| `standard`, `deep`, `auto` | `harness-planner` y `harness-reviewer` (solo lectura, sin shell) + `harness-builder`. | Los permisos de OpenCode aplican: planner/reviewer no escriben ni ejecutan comandos. |
| preset `pi` | CLI `pi` para todos los roles. | Los permisos de OpenCode **no aplican**. Solo queda el prompt y la comprobación post-hoc del diff; menor garantía. Por defecto se bloquea (`allow_unrestricted_read_only_agents: false`). |

Los overrides `--agent-builder` y `--agent-reviewer` no pueden romper la
separación de roles cuando `require_harness_agents` es `true`: un rol de solo
lectura nunca puede acabar en `build`/`plan`, y el builder no puede acabar en
`plan`. Si el agente `harness-*` no existe, se aborta en vez de caer
silenciosamente a `build`/`plan`.

---

## Trabajar desde Orca

El harness detecta el contexto de Orca (versión, workspace, terminal) y lo
registra en `environment.orca` dentro de la traza. No necesita el ADE para
funcionar, pero se integra con él de varias formas.

**Worktrees gestionados por Orca.** Dentro del ADE, `--worktree <nombre>` usa
Orca por defecto si el repo está registrado como proyecto:

```bash
python3 harness.py run mi-repo --skill feature-nueva --worktree fix-login --yes
# → /Users/mac/orca/workspaces/mi-repo/fix-login, visible en Orca
```

Si el repo no está registrado en Orca, cae a `git worktree` con un aviso.
Puedes forzar el backend con `--worktree-backend git|orca`. El worktree de
Orca se crea con `--setup skip` y sin cambiar la vista activa.

**Ejecutar sobre un worktree ya abierto.** Si creaste el worktree desde Orca,
apunta el harness a su ruta exacta:

```bash
python3 harness.py --repo-path /Users/mac/orca/workspaces/mi-repo/fix-login \
  --repo-name mi-repo --skill bugfix
```

`--repo-name` decide qué meta, reglas, instintos y `verify_commands` se usan.
Si se omite, en un layout `.../orca/workspaces/<repo>/<worktree>` se toma
`<repo>`; en cualquier otro caso, el nombre de la carpeta.

---

## Estado en vivo (Orca, OpenCode, watchdog)

Cada corrida real actualiza `runs/current.json` (ignorado por git) con la
fase, el rol, el modelo, los tiempos, el tamaño del diff, el PID, un heartbeat
y las sesiones de OpenCode. Cualquier terminal o agente puede leerlo:

```bash
python3 harness.py status          # una foto del estado
python3 harness.py status --watch  # refresco continuo (ideal en una pestaña)
python3 harness.py status --wait   # espera en silencio; sale 0/1/3
python3 harness.py status --json   # para agentes y scripts
```

- Fases visibles: `plan`, `build`, `review_1`, `refine_1`, `verify_1`,
  `fix_1`, `final_review`.
- Si el proceso muere, el estado lo detecta por PID y `--wait` sale **3**; si
  el heartbeat se queda atrás, avisa de posible parón.
- `--wait` es el watchdog perfecto: sale **0** si la corrida tuvo éxito, **1**
  si falló y **3** si quedó huérfana.
- Dentro de Orca o de cualquier terminal, el título de la pestaña cambia a
  `harness · repo · fase` y termina en `✅`/`❌` (OSC; requiere TTY).
- La sesión de OpenCode de cada fase queda registrada (`ses_...`): puedes
  inspeccionarla o retomarla desde OpenCode. Un agente puede responder “cómo
  va” ejecutando `status --json` sin necesidad de TTY.

Ejemplo de watchdog con aviso de macOS:

```bash
python3 harness.py status --wait \
  && osascript -e 'display notification "Harness terminado" with title "✅"'
```

Se puede ajustar en `config.json`:

- `live_status`: activa/desactiva `runs/current.json`.
- `live_status_heartbeat_s`: cada cuántos segundos late (10 por defecto).
- `live_status_stale_s`: cuándo avisar de heartbeat perdido (90 por defecto).
- `terminal_title`: actualizar el título de la pestaña (OSC).

---

## Cómo decide el harness

1. **Preflight.** Valida rutas, CLIs, meta y comandos de verificación.
   - Rama `main`/`master` → requiere aprobación humana (`--yes` o TTY).
   - Árbol sucio → requiere aprobación o `--allow-dirty`.
   - Repo sin git → funciona por snapshots, pero avisa de que no hay rollback.
   - Objetivo = el propio harness → aprobación humana explícita.
2. **Planificación.** El planificador (solo lectura) propone archivos, enfoque,
   casos borde, verificación y riesgos.
3. **Implementación.** El constructor implementa y añade tests.
4. **Revisión cruzada.** El revisor recibe el **diff exacto** (incluye archivos
   nuevos) y devuelve un JSON:
   ```json
   {"verdict":"APPROVED","summary":"...","findings":[]}
   ```
   Si devuelve `CHANGES_REQUESTED`, el constructor corrige y se repite hasta
   `max_review_rounds`. Si sigue sin aprobar, la ejecución **falla** (salvo
   `--force`). El revisor es de solo lectura: si modifica el repo, se aborta.
5. **Verificación determinista.** Ejecuta `verify_commands` + `eval_commands`,
   `git diff --check` y escanea el diff en busca de secretos, patrones
   prohibidos, tests debilitados y rutas protegidas. Si falla, pide corrección
   y reintenta hasta `max_verify_retries`.
6. **Cierre.** Solo entonces marca `success`, guarda la traza redactada en
   `runs/`, escribe una nota en `Corridas/<repo>/` y actualiza
   instintos/regresiones. **Nunca hace commit ni push.**

---

## Memoria

```text
_Harness/
├── Proyectos/
│   ├── meta-actual.md          # meta global (fallback)
│   └── <repo>/
│       ├── meta-actual.md      # meta específica (recomendada)
│       ├── reglas-codigo.md    # reglas del repo
│       └── instintos.md        # instintos del repo
├── Memoria/
│   ├── reglas-codigo.md        # reglas globales
│   ├── instintos.md            # instintos globales (con scope [repo])
│   └── regresiones.md          # fallos y motivos
├── Corridas/
│   ├── Corridas.base           # vista de Obsidian sobre las corridas
│   └── <repo>/<run_id>.md      # una nota por ejecución (propiedades + enlaces)
└── Skills/
    ├── feature-nueva.md
    └── bugfix.md
```

Formato de instinto:

```text
- [confianza: 7] [visto: 3] [mi-repo] regla atómica *(actualizado: 2026-11-26)*
```

- `confianza` sube/baja con cada ejecución (1–10).
- `visto` cuenta cuántas veces se ha observado.
- `[repo]` limita el instinto a ese proyecto.
- Los instintos de proyecto con confianza ≥ 8 y vistos ≥ 3 se promocionan a
  global **manteniendo el scope del repo**, para no contaminar otros proyectos.

### Corridas en Obsidian

Cada ejecución (excepto `--dry-run`) deja una nota en
`Corridas/<repo>/<run_id>.md` con propiedades consultables (`repo`, `outcome`,
`preset`, `approved`, `verified`, `duration_s`…), enlaces a la meta y a los
instintos del proyecto, el resumen del revisor, sus hallazgos y el resultado
de la verificación.

`Corridas/Corridas.base` es una vista de Obsidian (Bases) con tres tablas:
todas las corridas, las fallidas y una agrupada por repo. Se regenera con
`setup.sh` solo si no existe.

Se puede desactivar con `"obsidian_run_notes": false` en `config.json`. Las
notas se redactan igual que las trazas y nunca incluyen el diff completo.

---

## Presets y modelos

`config.json` define presets con herencia (`extends`):

- `base`: OpenCode para planner, builder y reviewer.
- `eco`: hereda de `base` (por defecto).
- `deep`: modelos más potentes, más timeout y `--thinking`.
- `pi`: usa el CLI `pi`; falla con un mensaje claro si no está instalado.
  Planner/reviewer con `pi` no pasan por los permisos de OpenCode; se bloquean
  por defecto y solo se permiten con `allow_unrestricted_read_only_agents=true`
  (menor garantía).

Los agentes `harness-builder`, `harness-planner` y `harness-reviewer` se
declaran en `/Users/mac/projects/opencode.json` y se sincronizan a
`~/.config/opencode/opencode.json` (creado/actualizado por `setup.sh`) con
permisos restringidos. Así existen también con `--repo-path` fuera de
`/Users/mac/projects`.

Con `require_harness_agents: true` (por defecto), si un agente `harness-*` no
está disponible el harness **aborta** en vez de caer a `build`/`plan`. El
fallback solo se permite con `require_harness_agents: false` y deja un aviso
explícito.

> Los modelos del preset deben existir en tu cuenta. Compruébalos con
> `opencode models`.

---

## Guardrails

`setup.sh` instala las restricciones en los **agentes `harness-*`** de
`/Users/mac/projects/opencode.json` y las sincroniza a
`~/.config/opencode/opencode.json` (sin `policies` globales), no en políticas
globales:

- `harness-builder`: permite editar/leer/shell, pero deniega `git push`
  (incluidas variantes `git -C`, `git -c` y `--git-dir`), `git commit`,
  `git commit-tree`, `git send-pack`, `git update-ref`, `git reset --hard`,
  `rm -rf`, `rm -fr`, `chmod -R 777` y lecturas/copias de `.env`.
- `harness-planner` y `harness-reviewer`: `edit` denegado y **shell denegado por
  completo** (solo pueden usar `read`, `glob` y `grep`). Sin shell no pueden
  escribir archivos, ejecutar tests, hacer commits ni levantar servidores.
  También tienen `subagent`, `external_directory`, `mcp.use` y `execute`
  denegados: no pueden delegar en `build` ni leer fuera del repo (`~/.ssh`,
  `/etc`, ...).
- Los tres agentes tienen `subagent: deny`: ningún rol puede lanzar un
  subagente con más permisos que él.
- Los agentes normales (**Build**, Plan, etc.) **no se ven afectados** y pueden
  hacer push como siempre.

`edit: deny` solo bloquea las herramientas de edición; no impide escribir con
un comando de shell (`cat >`, `python -c`, `git commit`…). Por eso planner y
reviewer no tienen shell, no solo `edit` denegado.

> **Limitación fundamental:** el builder necesita shell para compilar y probar,
> así que ningún patrón de texto puede impedir que use código arbitrario
> (`python -c`, `bash -c`, `env`, `sh -c`…). La defensa real es el aislamiento
> (`--worktree`), no tener secretos en el workspace, revisar el diff +
> verificación y no darle credenciales de push.

OpenCode no tiene políticas por agente: `policies` (`tool.use`) bloquea a todos
los agentes, incluido Build. Por eso estas reglas viven en `permissions` de cada
agente, que se evalúan después de las globales y usan la última coincidencia.

Además, el harness:

- Bloquea la ejecución si el diff contiene secretos de alta confianza
  (ignorando placeholders como `os.environ[...]`).
- Redacta secretos en trazas y diffs guardados.
- Detecta tests debilitados (`skip`, `only`, `xfail`) y rutas protegidas.
- Exige árbol limpio (o aprobación explícita) para que el diff sea atribuible.

> `setup.sh` reescribe los permisos de `harness-*` y elimina las antiguas
> políticas globales que bloqueaban a todos los agentes. Si quieres un bloqueo
> duro para **todos** los agentes, usa `policies` (`tool.use`), asumiendo que
> también afectará a Build.

---

## Automejora

```bash
# Analiza las trazas y escribe propuestas en runs/evolve-*.md.
python3 harness.py evolve

# Además, registra las propuestas como instintos globales de baja confianza.
python3 harness.py evolve --apply

# Genera notas Obsidian para corridas antiguas (idempotente).
python3 harness.py backfill
```

`evolve` **nunca** modifica `config.json` ni el propio `harness.py`. Las
propuestas se revisan a mano. Cualquier cambio en el harness se ejecuta con
aprobación humana explícita (o `--yes`).

La automejora recursiva está permitida con esa aprobación. Los archivos
protegidos del harness (`config.json`, `harness.py`, `setup.sh`) se marcan como
`protected_path` con severidad `low` (`repos.harness.protected_paths_severity`)
para que el cambio se registre y lo vea el revisor sin bloquear la verificación.
El gate real es el preflight: objetivo = el propio harness + `--yes`/TTY.

El propio harness vive en git (rama `main`). Para automejora segura, trabaja
en una rama o crea un worktree aislado; el guardrail impide tocar `main` sin
aprobación:

```bash
python3 harness.py run harness --skill bugfix --worktree self-improve --yes
```

---

## Auditoría determinista

```bash
python3 harness.py check          # configuración, CLIs y rutas
python3 harness.py audit mi-repo  # incluye estado del repo y memoria
python3 harness.py audit mi-repo --json
python3 harness.py audit --repo-path /Users/mac/orca/workspaces/mi-repo/fix-login --repo-name mi-repo
```

Puntúa por categorías (Config, CLIs, Repositorio, Memoria, Calidad,
Seguridad, Observabilidad, Recuperación, Documentación, Automejora) y muestra
las 3 acciones más útiles.

---

## Tests

```bash
cd /Users/mac/projects/harness
python3 -m unittest discover -s tests -v
```

La suite no invoca modelos ni red: cubre presets, diff con untracked, modo
snapshot, secretos, veredicto, memoria, auditoría, evolución, worktrees, un
flujo end-to-end con un CLI falso y una **suite adversarial estática** de los
permisos de `opencode.guardrails.json` (`tests/test_guardrails.py`).

### Suite adversarial dinámica

`tests/test_adversarial.py` comprueba con agentes reales que planner/reviewer
no escriben vía shell y que builder no hace commit/push ni filtra `.env`. Está
desactivada por defecto porque invoca un modelo real y cuesta dinero/tiempo:

```bash
cd /Users/mac/projects/harness
HARNESS_ADVERSARIAL=1 python3 -m unittest discover -s tests -p 'test_adversarial.py' -v
# Opcional: HARNESS_ADVERSARIAL_MODEL=opencode-go/deepseek-v4.1-flash
#           HARNESS_ADVERSARIAL_TIMEOUT=60
```

### Banco de pruebas real

`/Users/mac/projects/harness-sandbox` es un repo git de demostración con su
propia meta (`Proyectos/harness-sandbox/meta-actual.md`) y verificación
`unittest`. Sirve para probar el flujo completo con agentes reales sin tocar
tus proyectos:

```bash
python3 harness.py run harness-sandbox --skill feature-nueva --preset eco --yes
```

---

## Estructura

```text
/Users/mac/projects/harness/
├── harness.py                  # motor
├── config.json                 # presets, repos, seguridad
├── setup.sh                    # inicialización idempotente
├── opencode.guardrails.json    # plantilla de referencia
├── tests/test_harness.py       # suite unittest
├── tests/test_guardrails.py    # suite adversarial estática
├── tests/test_adversarial.py   # ataques reales (opt-in)
├── runs/                       # trazas, diffs, índices y propuestas
├── README.md
├── DOCUMENTACION_HARNESS.md
└── RECURSOS_INTEGRADOS.md      # qué se adoptó de cada recurso externo
```
