# Arquitectura del harness doméstico multi-agente

Documento de referencia del harness que vive en
`/Users/mac/projects/harness`. Describe la visión, las decisiones tomadas, el
flujo real y los límites conocidos. Para el uso diario, ver `README.md`. Para
el mapa de recursos externos, ver `RECURSOS_INTEGRADOS.md`.

---

## 1. Visión

- **Orquestador agnóstico de CLI.** `harness.py` no sabe de proveedores; los
  presets de `config.json` dicen qué CLI, modelo y agente usar en cada rol.
- **Autonomía con verificación.** El agente constructor no se autoevalúa: un
  revisor independiente examina el diff exacto y una batería determinista
  (tests, `git diff --check`, escaneo de seguridad) decide si el trabajo
  sirve.
- **Memoria externa y corregible.** Reglas, skills, instintos y regresiones
  viven en Markdown dentro de Obsidian. Se pueden leer, editar y auditar a
  mano.
- **Guardrails antes que velocidad.** No se trabaja en `main`/`master`, no se
  hace `push`, no se toca el propio harness sin aprobación y no se declara
  éxito sin evidencia.

---

## 2. Decisiones de diseño

| Área | Decisión | Motivo |
| :--- | :--- | :--- |
| Ubicación de proyectos | `/Users/mac/projects/` | Fuera de carpetas sincronizadas; rutas estables. |
| Memoria | `/Users/mac/obsidian-harness/_Harness/` | Markdown local, sin iCloud ni bloqueos. |
| Motor | Python 3 estándar | Sin dependencias; fácil de auditar y portar. |
| CLI por defecto | OpenCode (`build`/`plan` + agentes restringidos) | Ya instalado y con `--format json`. |
| CLI opcional | `pi` | El preset existe, pero no se asume instalado. |
| Presets | `base`, `eco` (defecto), `deep`, `pi` con `extends` | Alternar coste/calidad sin duplicar configuración. |
| Memoria evolutiva | Instintos atómicos con confianza, visto y scope | Evita volcar trazas largas y permite promoción controlada. |
| Worktrees | `--worktree` con backend `auto\|git\|orca` | Dentro de Orca el worktree aparece en el ADE; fuera se usa git. |
| Checkouts externos | `--repo-path` y `--repo-name` | Permite ejecutar sobre worktrees de Orca fuera de `base_projects`. |
| Revisión | Veredicto JSON + gate real | Un “revisado” sin aprobación explícita no significa nada. |
| Auditoría | `audit` determinista por categorías | Saber qué falta sin depender de otro modelo. |
| Automejora | `evolve` propone; el humano decide | Evita que el harness se reescriba solo. |

---

## 3. Estructura

```text
/Users/mac/
├── obsidian-harness/_Harness/
│   ├── Proyectos/
│   │   ├── meta-actual.md              # meta global (fallback)
│   │   ├── _plantilla/meta-actual.md   # plantilla
│   │   └── <repo>/
│   │       ├── meta-actual.md          # meta del repo
│   │       ├── reglas-codigo.md        # reglas del repo
│   │       └── instintos.md            # instintos del repo
│   ├── Memoria/
│   │   ├── reglas-codigo.md            # reglas globales
│   │   ├── instintos.md                # instintos globales con [repo]
│   │   └── regresiones.md              # fallos y motivos
│   └── Skills/
│       ├── feature-nueva.md
│       └── bugfix.md
└── projects/
    ├── opencode.json                   # guardrails y agentes harness-*
    └── harness/
        ├── harness.py
        ├── config.json
        ├── setup.sh
        ├── opencode.guardrails.json    # plantilla de referencia
        ├── tests/test_harness.py
        ├── runs/                       # trazas, diffs, índice, evolve-*.md
        ├── README.md
        ├── DOCUMENTACION_HARNESS.md
        └── RECURSOS_INTEGRADOS.md
```

---

## 4. Flujo de una ejecución

```text
preflight
  ├─ valida repo, CLIs, meta y verify_commands
  ├─ bloquea main/master y árbol sucio sin aprobación
  ├─ si el repo es el harness → aprobación humana explícita
  └─ crea lock en runs/.lock
        ↓
plan (planner, solo lectura)
        ↓
build (builder)
        ↓
review (reviewer, solo lectura, diff exacto)
  ├─ APPROVED → sigue
  └─ CHANGES_REQUESTED → refine (builder) y nueva revisión
        ↓
verify (determinista)
  ├─ verify_commands + eval_commands
  ├─ git diff --check
  ├─ escaneo de secretos / patrones prohibidos / tests debilitados
  └─ si falla → fix (builder) y reintento acotado
        ↓
success
  ├─ traza redactada en runs/<run_id>.json
  ├─ diff en runs/<run_id>.diff
  ├─ línea en runs/index.jsonl
  └─ instintos/regresiones actualizados
```

Puntos clave:

- El **revisor** recibe el diff completo, incluidos archivos nuevos
  (`git ls-files --others`), y el estado `git status`.
- Si el revisor modifica el repo (aunque sea por shell), el hash del diff
  cambia y la ejecución se aborta.
- La verificación **bloquea** con hallazgos `high` o `medium`.
- `--force` permite saltarse un rechazo del revisor, pero queda registrado en
  la traza (`forced: true`).

Durante la ejecución se actualiza `runs/current.json` con fase, rol, modelo,
tiempos, diff, PID, heartbeat y sesiones de OpenCode. `harness.py status`
(con `--watch`, `--wait` o `--json`) lo expone a Orca, OpenCode o a un
watchdog; el título de la pestaña refleja la fase cuando hay TTY.

---

## 5. Memoria e instintos

Formato:

```text
- [confianza: 7] [visto: 3] [mi-repo] regla atómica *(actualizado: 2026-11-26)*
```

- La confianza se mueve entre 1 y 10.
- `visto` cuenta observaciones.
- El scope `[repo]` limita la regla a ese proyecto.
- Promoción: proyecto con confianza ≥ 8 y visto ≥ 3 → copia a global
  **manteniendo el scope del repo**.
- La memoria global sin scope se considera universal (por ejemplo,
  propuestas de `evolve`).
- Cada repo puede tener sus propias reglas y skills en
  `Proyectos/<repo>/`.

`regresiones.md` registra fallos con fecha y repo para no repetirlos.

---

## 6. Presets

```json
"base": {
  "builder":  { "cli": "opencode", "agent": "harness-builder",  "model": "..." },
  "planner":  { "cli": "opencode", "agent": "harness-planner",  "model": "..." },
  "reviewer": { "cli": "opencode", "agent": "harness-reviewer", "model": "..." }
},
"eco":  { "extends": "base" },
"deep": { "extends": "base", "builder": { "model": "...", "extra_args": ["--thinking"] } },
"pi":   { "extends": "base", "builder": { "cli": "pi", "args_template": ["--prompt", "{prompt}"] } }
```

- La fusión es profunda y detecta ciclos.
- Si un agente `harness-*` no existe en OpenCode, se usa `build`/`plan`.
- Si un CLI no está instalado, `preflight` falla con un mensaje claro.

---

## 7. Guardrails

1. **OpenCode** (`/Users/mac/projects/opencode.json`): restricciones **por
   agente** en `agents.harness-*.permissions`:
   - `harness-builder`: edita, pero `deny` para `git push` (también con `-C`,
     `-c`, `--git-dir`), `git commit`, `git reset --hard`, `rm -rf`,
     `chmod -R 777` y `.env`.
   - `harness-planner` y `harness-reviewer`: `edit` denegado y **shell
     denegado por completo**; solo lectura, glob y grep. No pueden escribir,
     ejecutar tests, commitear ni levantar servidores.
   - Los agentes normales (Build, Plan) no se ven afectados.
   - Se usan `permissions` y no `policies` porque `tool.use` bloquea a todos
     los agentes, incluido Build. `edit: deny` no basta para un planner
     read-only: un comando de shell también puede escribir.
2. **Harness**:
   - Rama `main`/`master` → aprobación.
   - Árbol sucio → aprobación o `--allow-dirty`.
   - Automejora → aprobación explícita.
   - Diff con secretos/patrones prohibidos/tests debilitados → bloqueo.
   - Trazas y diffs redactados antes de guardarse.
   - Nunca `commit` ni `push`.

> Un bloqueo global duro exigiría `policies` en
> `~/.config/opencode/opencode.json`, que afectaría también a Build. El harness
> mantiene además sus propios guardrails (prompt + escaneo del diff).

---

## 8. Auditoría y automejora

`harness.py audit [repo]` puntúa 0–100 por categorías y muestra las 3 acciones
más útiles. `check` es la versión sin repo concreto y falla solo con errores
duros.

`harness.py evolve` analiza `runs/*.json` y escribe
`runs/evolve-<fecha>.md` con propuestas:

- tasa de éxito baja,
- fases con más fallos,
- skills o presets problemáticos,
- duración/coste medio.

`--apply` registra las propuestas como instintos globales de baja confianza.
Nunca modifica `config.json` ni `harness.py`.

---

## 9. Tests

```bash
python3 -m unittest discover -s tests -v
```

Cubren:

- herencia y ciclos de presets,
- validación de rutas,
- diff con tracked, untracked y modo snapshot,
- escaneo de secretos/placeholders/patrones,
- veredicto JSON y fallback de texto,
- parseo de eventos JSON de OpenCode,
- instintos, promoción y aislamiento por repo,
- auditoría,
- evolución,
- dos flujos end-to-end con un CLI falso (aprobado y rechazado).

---

## 10. Límites conocidos

- Sin `git` no hay rollback ni diff tan preciso; se usa snapshot.
- El escaneo de secretos es heurístico y de alta confianza, no exhaustivo.
- La calidad del resultado depende del modelo elegido; el harness garantiza
  el proceso, no el talento del modelo.
- `pi` no está instalado por defecto.
- Los permisos de `harness-*` se reescriben con `setup.sh`; ajústalos ahí si
  quieres cambiar qué comandos puede ejecutar cada agente.

---

## 11. Próximos pasos sugeridos

1. Crear metas por repo en `Proyectos/<repo>/meta-actual.md`.
2. Añadir `eval_commands` (criterios de aceptación ejecutables) a los repos
   importantes.
3. Ejecutar `evolve` tras una semana de uso y revisar las propuestas.
4. Usar worktrees (`--worktree`) o ramas para la automejora del harness; `main`
   está protegido por el guardrail.
