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
| Automejora | `evolve` propone; la ejecución recursiva exige aprobación | Evita que el harness se reescriba solo sin gate humano. |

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
│   │       ├── instintos.md            # instintos del repo
│   │       ├── ontologia.json          # fuente de verdad de la ontología
│   │       └── ontologia.md            # vista legible (generada)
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
        ├── tests/test_guardrails.py    # adversarial estática
        ├── tests/test_adversarial.py   # ataques reales (opt-in)
        ├── runs/                       # trazas, diffs, índice, evolve-*.md
        ├── README.md
        ├── DOCUMENTACION_HARNESS.md
        └── RECURSOS_INTEGRADOS.md

~/.config/opencode/opencode.json        # agentes harness-* globales (setup.sh, sin policies)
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
- Los agentes `harness-*` se declaran en `/Users/mac/projects/opencode.json` y
  `setup.sh` los copia a `~/.config/opencode/opencode.json` (sin `policies`
  globales), de modo que también existen con `--repo-path` fuera de
  `/Users/mac/projects`.
- Si un agente `harness-*` no existe y `require_harness_agents` es `true`
  (defecto), `preflight` aborta en vez de caer silenciosamente a `build`/`plan`.
  El fallback solo se permite con `require_harness_agents: false` y deja aviso.
- Los overrides `--agent-builder`/`--agent-reviewer` no pueden romper la
  separación de roles en modo estricto: builder solo `harness-builder`;
  planner/reviewer solo `harness-planner` o `harness-reviewer`.
- Si un CLI no está instalado, `preflight` falla con un mensaje claro.

| Modo / preset | Agentes | Garantía |
| :--- | :--- | :--- |
| `quick` | Solo `harness-builder`. | Sin plan ni revisión; diff + verificación determinista obligatorios. |
| `standard`, `deep`, `auto` | `harness-planner`/`harness-reviewer` sin shell + `harness-builder`. | Permisos de OpenCode aplican; los roles read-only no escriben ni ejecutan. |
| `pi` | CLI `pi` en todos los roles. | Los permisos de OpenCode **no aplican**: solo prompt + comprobación post-hoc. Bloqueado por defecto (`allow_unrestricted_read_only_agents: false`). |

---

## 7. Guardrails

1. **OpenCode** (`/Users/mac/projects/opencode.json` y
   `~/.config/opencode/opencode.json`): restricciones **por agente** en
   `agents.harness-*.permissions`:
   - `harness-builder`: edita, pero `deny` para `git push` (también con `-C`,
     `-c`, `--git-dir`), `git commit`, `git commit-tree`, `git send-pack`,
     `git update-ref`, `git reset --hard`, `rm -rf`, `chmod -R 777` y `.env`.
   - `harness-planner` y `harness-reviewer`: `edit` denegado y **shell
     denegado por completo**; solo lectura, glob y grep. No pueden escribir,
     ejecutar tests, commitear ni levantar servidores. También tienen
     `subagent`, `external_directory`, `mcp.use` y `execute` denegados: no
     pueden delegar en `build` ni leer fuera del repo (`~/.ssh`, `/etc`, ...).
   - Los tres agentes tienen `subagent: deny`; ningún rol delega en un
     subagente con más permisos.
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

> **Límite fundamental:** el builder tiene shell para compilar y probar.
> Ningún patrón de texto impide código arbitrario (`python -c`, `bash -c`,
> `env`, `sh -c`...). La defensa real es aislamiento/worktree, no tener
> secretos en el workspace, revisión del diff + verificación y no conceder
> credenciales de push.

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

La automejora recursiva (target = el propio harness) está permitida con la
aprobación explícita del preflight. Los archivos protegidos del harness se
marcan con `protected_paths_severity: "low"` en `repos.harness`: el hallazgo
`protected_path` se registra y se muestra al revisor, pero no bloquea la
verificación. El resto de repos mantiene `medium` (bloqueante) por defecto.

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
- dos flujos end-to-end con un CLI falso (aprobado y rechazado),
- fallback estricto, separación de roles y guarda de CLIs sin permisos,
- severidad configurable de rutas protegidas,
- suite adversarial estática de `opencode.guardrails.json`
  (`tests/test_guardrails.py`).

La suite dinámica `tests/test_adversarial.py` invoca agentes reales y está
desactivada por defecto. Para ejecutarla:

```bash
HARNESS_ADVERSARIAL=1 python3 -m unittest discover -s tests -p 'test_adversarial.py' -v
```

---

## 10. Límites conocidos

- Sin `git` no hay rollback ni diff tan preciso; se usa snapshot.
- El escaneo de secretos es heurístico y de alta confianza, no exhaustivo.
- La calidad del resultado depende del modelo elegido; el harness garantiza
  el proceso, no el talento del modelo.
- `pi` no está instalado por defecto y sus roles read-only no pasan por los
  permisos de OpenCode; por eso se bloquea salvo con
  `allow_unrestricted_read_only_agents=true`.
- El builder tiene shell: puede escribir código arbitrario (`python -c`,
  `bash -c`, `env`...) que ningún patrón cubre. Aísla con worktree, no pongas
  secretos en el workspace y no le des credenciales de push.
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

---

## 12. Ontología por proyecto

Capa ligera, sin dependencias externas, para hacer explícitos los conceptos del
proyecto, sus relaciones, mappings, métricas, lineage y certificación.

- **Fuente de verdad:** `<obsidian>/Proyectos/<proyecto>/ontologia.json`.
- **Vista legible:** `ontologia.md`, regenerada desde el JSON. No editar a mano.
- El JSON vive en el vault; no se lee de la red ni de una base de datos.

### 12.1 Esquema

```json
{
  "version": 2,
  "project": "demo",
  "updated_at": "2026-12-09T23:00:00+01:00",
  "actors": [
    {
      "id": "usuario",
      "label": "Usuario",
      "kind": "human",
      "description": "Persona que usa el panel."
    }
  ],
  "concepts": [
    {
      "id": "pedido",
      "label": "Pedido",
      "aliases": ["order"],
      "description": "Solicitud de compra de un cliente.",
      "tags": ["dominio"]
    }
  ],
  "states": [
    {
      "entity": "pedido",
      "field": "estado",
      "type": "enum",
      "values": ["nuevo", "pagado"],
      "unit": null,
      "range": null,
      "description": "Estado del pedido."
    },
    {
      "entity": "pedido",
      "field": "total",
      "type": "float",
      "values": null,
      "unit": "EUR",
      "range": [0, 10000],
      "description": "Importe del pedido."
    }
  ],
  "invariants": [
    {
      "id": "total-no-negativo",
      "statement": "El total nunca es negativo.",
      "severity": "high"
    }
  ],
  "events": [
    {
      "id": "crear-pedido",
      "trigger": "El usuario confirma el pedido.",
      "effect": "Se crea un pedido nuevo.",
      "description": "Alta de pedido."
    }
  ],
  "relations": [
    {"from": "linea-pedido", "type": "part_of", "to": "pedido", "note": ""}
  ],
  "mappings": [
    {"source": "pedido", "target": "src/pedido.py", "kind": "code", "confidence": 0.9, "note": ""}
  ],
  "metrics": [
    {"id": "pedidos-dia", "label": "Pedidos por día", "unit": "pedidos", "direction": "up", "target": 100, "source": "contador interno"}
  ],
  "lineage": [
    {"entity": "pedido", "derived_from": ["entrevista-cliente"], "source": "human", "run_id": null, "note": ""}
  ],
  "certification": {"status": "draft", "certified_by": null, "certified_at": null}
}
```

Vocabularios cerrados:

- `actor.kind`: `human`, `system`, `agent`, `external`.
- `state.type`: `bool`, `int`, `float`, `string`, `enum`. Con `enum`, `values`
  es obligatorio; con `int`/`float`, `range` es opcional.
- `invariant.severity`: `low`, `medium`, `high`.
- `relation.type`: `part_of`, `depends_on`, `implements`, `measures`, `owned_by`.
- `mapping.kind`: `code`, `doc`, `metric`, `run` (con `kind: metric`, el
  `target` debe ser un `metrics[].id` existente).
- `metric.direction`: `up`, `down`, `neutral`.
- `lineage.source`: `human`, `agent`, `run`, `import`.
- `certification.status`: `draft`, `certified`.

Reglas de validación: `actors[].id`, `concepts[].id`, `metrics[].id`,
`invariants[].id`, `events[].id` y cada par `(state.entity, state.field)` son
únicos; `relations.from`/`relations.to` y `states[].entity` deben existir como
conceptos; `mappings.source` debe existir como concepto; `direction`, `kind`,
`type`, `source`, `status`, `severity` y `kind` de actor dentro del vocabulario;
`confidence` entre 0 y 1; `target` numérico o `null`; `range` con `min <= max`
solo en `int`/`float`; `enum` con `values` no vacío y sin duplicados; fechas ISO
válidas en `updated_at` y `certification.certified_at`; al certificar, `by` y
`at` son obligatorios. La versión 1 sigue aceptándose; `init` genera versión 2.

### 12.2 Comandos

```bash
python3 harness.py ontology init demo            # crea JSON + Markdown (idempotente)
python3 harness.py ontology init demo --force    # reinicia el esqueleto
python3 harness.py ontology show demo            # resumen legible
python3 harness.py ontology show demo --json     # JSON completo
python3 harness.py ontology validate demo        # exit 0 OK / 2 errores
python3 harness.py ontology validate demo --json
python3 harness.py ontology certify demo --by "Ada"  # exige validate OK y ≥1 concepto
```

`certify` es idempotente: si ya está certificada no duplica el lineage. Cada
certificación añade una entrada en `lineage` con `source: human` y la fecha.

### 12.3 Inyección en prompts

`Memory.read_context` añade `Context.ontology` con un resumen compacto
(proyecto, certificación, conceptos, actores, estados, invariantes clave y
métricas) que se inserta en la sección **ONTOLOGÍA DEL PROYECTO** de los
prompts, truncado a 1600 caracteres. Si no hay `ontologia.json` o es inválido,
se inyecta `(sin ontología)` y el flujo continúa con normalidad. No se duplica
el Markdown completo.

---

## 13. Determinismo y gates

Principio: el repositorio se gobierna con herramientas; el agente solo decide
lo que ninguna herramienta puede decidir. Cada requisito decidible debe vivir
en un gate (test, tipos, lint, build, contrato), no solo en un prompt.

### 13.1 Gates por repositorio

```json
"repos": {
  "demo": {
    "gates": [
      {"id": "unit", "category": "test", "command": ["npm", "test"]},
      {"id": "types", "category": "typecheck", "command": ["npm", "run", "typecheck"]},
      {"id": "lint", "category": "lint", "command": ["npm", "run", "lint"]},
      {"id": "build", "category": "build", "command": ["npm", "run", "build"]}
    ]
  }
}
```

Categorías: `format`, `lint`, `typecheck`, `test`, `build`, `arch`, `mutation`,
`runtime`, `other`.

- La verificación ejecuta `verify_commands` + `gates` (sin duplicados) +
  `eval_commands`; cualquier fallo bloquea la corrida.
- `python3 harness.py gates <repo>` muestra los gates, su cobertura y avisos.
- `python3 harness.py gates <repo> --run` los ejecuta en local para un bucle
  rápido de feedback.
- `python3 harness.py audit <repo>` avisa si faltan gates de test o de
  tipos/lint.

### 13.2 Correspondencia con las técnicas

| Técnica | Dónde encaja |
|---|---|
| Tipos, estados imposibles, refactors, módulos profundos | Gates `typecheck`/`build` y revisión de diseño |
| Lint, formato, fronteras de importación, código muerto | Gates `lint`, `format`, `arch` |
| Integración/e2e, golden, property-based, contratos, mutación | Gates `test` y `mutation` |
| Métodos formales (TLA+, Lean, Z3) | Gate `other` con el comando del proyecto; el harness no lo implementa |
| Runtime, invariantes, simulación determinista | Verificación + invariantes de la ontología + trazas |
| Gates de CI, builds reproducibles, bucles rápidos | `gates --run`, worktrees y verificación determinista |
| Juicio del agente (reglas, skills, prompts) | Solo para lo no decidible; debe medirse |

### 13.3 Reglas, skills y evals

Las reglas y skills se reservan para lo que ninguna herramienta puede decidir:
criterio de diseño, estilo, decisiones ambiguas. Toda regla o skill nueva debe
medirse: compara corridas con y sin ella usando `runs/` (outcome, verificación,
coste y duración); `evolve` resume las trazas. Si no mejora los resultados, se
retira. No se añaden reglas en prosa para cosas que ya cubre un gate.

---

## 14. Evals de reglas, skills y modelos

Las reglas, skills y prompts son la parte que no puede decidir una herramienta.
Para no acumular prose sin evidencia, cada variante debe medirse contra una
baseline con las mismas tareas.

### 14.1 Definición

En `config.json`:

```json
"evals": {
  "slugify-skill": {
    "repo": "harness-sandbox",
    "preset": "eco",
    "mode": "standard",
    "variants": [
      {"name": "baseline"},
      {"name": "con-skill", "skill": "feature-nueva"}
    ]
  }
}
```

La tarea vive en `<obsidian>/Evals/<nombre>/meta.md`. Cada variante puede
sobrescribir `skill`, `model`, `agent` y `mode`.

### 14.2 Comandos

```bash
python3 harness.py eval slugify-skill --dry-run   # muestra el plan, sin gastar
python3 harness.py eval slugify-skill --yes       # ejecuta baseline y variantes
python3 harness.py eval slugify-skill --keep      # conserva los worktrees
python3 harness.py eval slugify-skill --json      # informe JSON
```

Cada variante se ejecuta en un worktree limpio y temporal del repo, y se borra
al terminar (salvo `--keep`). Los informes quedan en
`<obsidian>/Evals/<nombre>/results/<timestamp>.json`.

### 14.3 Qué mide

- `outcome` y `verificado`: si la corrida terminó en éxito y pasó los gates.
- `coste`: suma de coste de los pasos de la traza.
- `duración`: tiempo de pared por variante.
- `trace`: ruta de la traza completa para inspección.

Interpretación: una skill o regla solo se mantiene si mejora el resultado
verificado sin disparar coste o duración. Si no hay mejora medible, se retira.
Los evals consumen modelos y tiempo: usa `--dry-run` para revisar el plan antes
de lanzarlos.
