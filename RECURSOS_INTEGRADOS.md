# Recursos revisados e ideas integradas

Este documento responde a una pregunta concreta: **¿qué aporta cada recurso
al harness y qué se ha integrado de verdad?** No es un resumen de READMEs; es
un mapa de decisiones.

Recursos revisados:

1. `gentle-pi` (metodología de orquestación de agentes).
2. `jchicano/ai-toolkit` (catálogo de orquestación, ECC, Orca,
   oh-my-opencode-slim).
3. `jchicano/ecc-opencode-v2-port` (agentes, comandos, skills,
   `continuous-learning-v2`, `harness-audit.js`, `verification-loop`,
   `eval-harness`).

---

## 1. gentle-pi

### Qué aporta

- **ODD (Observe → Decide → Do):** separar observación, decisión y acción
  antes de tocar código.
- **Routing proporcional:** no gastar el mismo esfuerzo en un cambio trivial
  que en una migración.
- **Spec por referencia:** la tarea se define por un documento de meta, no por
  un prompt gigante que se reescribe en cada paso.
- **Revisión del cambio exacto:** el revisor debe ver el diff real, no un
  resumen del constructor.
- **Verifier independiente:** quien construye no se autoevalúa.
- **Fallbacks de modelo:** si el modelo principal falla, hay un plan B.
- **Modos de permisos:** lectura, escritura y acciones peligrosas se separan.

### Qué se integró

| Idea | Implementación en el harness |
| :--- | :--- |
| ODD | Fases separadas `plan` (solo lectura) → `build` → `review` → `verify`. |
| Routing proporcional | `--mode quick/standard/deep/auto`; `auto` decide por tamaño y palabras de riesgo de la meta. |
| Spec por referencia | La meta vive en `Proyectos/<repo>/meta-actual.md` y se inyecta íntegra, sin parafrasear. |
| Revisión del cambio exacto | El prompt del revisor incluye `diff.text` completo (tracked + untracked) y el estado de git. |
| Verifier independiente | El revisor usa otro agente/modelo (`harness-reviewer`), es de solo lectura y su veredicto es un gate real. |
| Fallbacks de modelo | `resolve_agent_name` cae a `build`/`plan` si el agente configurado no existe; presets alternativos (`eco`, `deep`, `pi`). |
| Modos de permisos | Agentes OpenCode con `edit: deny` para planner/reviewer y `permissions` que deniegan `push`, `reset --hard`, `rm -rf` y `.env` **solo en `harness-*`**; los agentes normales no se ven afectados. |

### Qué no se integró

- La implementación concreta de gentle-pi (su CLI y su formato interno). El
  harness es agnóstico: adopta las ideas, no el acoplamiento.
- Su sistema de routing automático completo; aquí `auto` es una heurística
  simple y explicable (longitud de meta + `high_risk_keywords`).

---

## 2. jchicano/ai-toolkit

### Qué aporta

- **Catálogo de orquestación:** comparación de patrones (orquestador único,
  enjambre, pipeline, etc.) y cuándo usar cada uno.
- **ECC (Everything Claude Code):** conjunto de agentes/comandos/skills con
  énfasis en verificación y aprendizaje continuo.
- **Orca:** gestión de worktrees y terminales para aislar ejecuciones.
- **oh-my-opencode-slim:** instalación de subagentes y perfiles para OpenCode.

### Qué se integró

| Idea | Implementación |
| :--- | :--- |
| Separación de roles | `planner`, `builder`, `reviewer` con prompts y permisos distintos. |
| Pipeline con gate | El flujo no avanza si la revisión o la verificación fallan. |
| Presets heredables | `base` → `eco`/`deep`/`pi` con `extends` y deep-merge. |
| Aislamiento opcional | `--worktree` con backend `auto\|git\|orca`: dentro del ADE crea el worktree en Orca (`/Users/mac/orca/workspaces/...`); fuera, usa git. |
| Integración con Orca ADE | Detección del entorno (`environment.orca` en la traza) y `--repo-path`/`--repo-name` para ejecutar sobre worktrees ya abiertos en Orca. |
| Conciencia de catálogo | La arquitectura documentada elige explícitamente un orquestador externo + CLIs, en lugar de un enjambre sin control. |

### Qué no se integró

- **Orca** como dependencia obligatoria: se integra cuando está presente
  (backend de worktrees y detección del entorno), pero el harness sigue
  funcionando fuera del ADE con `git worktree`.
- **oh-my-opencode-slim** como requisito: se documenta como opción, pero el
  harness funciona con OpenCode estándar y agentes propios.
- **Node.js**: el toolkit usa scripts JS; el harness es Python puro para no
  añadir un runtime que no está instalado.

---

## 3. jchicano/ecc-opencode-v2-port

### Qué aporta

- **`continuous-learning-v2`:** instintos atómicos con confianza, evidencia,
  scope proyecto/global y promoción.
- **`harness-audit.js`:** scorecard determinista por categorías.
- **`verification-loop`:** fases de verificación con reintentos.
- **`eval-harness`:** comandos de evaluación/aceptación además de los tests.
- **Agentes/comandos/skills** listos para OpenCode v2.

### Qué se integró

| Idea | Implementación |
| :--- | :--- |
| Instintos atómicos | Formato `- [confianza: N] [visto: M] [repo] regla *(actualizado: fecha)*`. |
| Evidencia y promoción | Los instintos de proyecto con confianza ≥ 8 y vistos ≥ 3 se copian a global con scope `[repo]`. |
| Scope por proyecto | Memoria en `Memoria/proyectos/<repo>/instintos.md`; el global filtra por `[repo]`. |
| Scorecard determinista | `harness.py audit` con categorías, severidad (`fail`/`warn`), score y top-3 acciones. |
| Verification loop | `max_verify_retries`: ejecuta comandos, pide corrección y reintenta. |
| Eval harness | `eval_commands` por repo, además de `verify_commands`. |
| Aprendizaje desde trazas | `harness.py evolve` analiza `runs/*.json` y escribe propuestas; `--apply` solo añade instintos de baja confianza. |
| Redacción de trazas | Secretos redactados antes de guardar `runs/<run_id>.json` y `.diff`. |

### Qué no se integró

- **`harness-audit.js` tal cual:** se reimplementó en Python para no depender
  de Node y para auditar también la configuración y la memoria del harness.
- **`continuous-learning-v2` completo:** se adoptó el modelo de datos
  (confianza/visto/scope/evidencia) y la promoción, no el pipeline de hooks.
- **Los agentes/comandos del port:** se usaron como referencia de permisos y
  formato; el harness define sus propios `harness-*` para no colisionar.

---

## 4. Fallos del borrador anterior que se corrigieron

El `harness.py` inicial tenía problemas reales que habrían dado falsos
positivos de éxito. Estos son los más importantes:

| Fallo | Corrección |
| :--- | :--- |
| `git diff` no veía archivos nuevos (untracked). | `collect_diff` añade untracked con cabecera `diff --git` y contenido. |
| La revisión no bloqueaba: si el revisor fallaba o no aprobaba, se seguía. | El veredicto es un gate; sin `APPROVED` la ejecución falla (salvo `--force`, marcado en traza). |
| `refine` no comprobaba el resultado. | Si la corrección falla, se aborta con `failed_refine`. |
| `run_id` con precisión de segundos (colisiones). | `run_id` con timestamp + UUID corto. |
| Sin lock: dos ejecuciones podían pisarse. | `flock` sobre `runs/.lock`. |
| `security_hook_check` bloqueaba prompts por substring (`.env` en textos legítimos). | El escaneo se hace sobre líneas añadidas del diff, con placeholders ignorados. |
| Meta global compartida entre repos. | Meta por proyecto con fallback global y aviso explícito. |
| `setup.sh` sobrescribía memoria. | `write_if_missing` + fusión de `opencode.json`. |
| `pi` ausente rompía el preset por defecto. | El preset por defecto es `eco` (OpenCode); `pi` es opcional y falla con mensaje claro. |
| Sin snapshot para repos no-git. | `snapshot_tree` + `diff_snapshots` para modo sin git. |
| Sin trazabilidad de coste/tokens. | Se parsean eventos `step_finish` de OpenCode y se guardan por paso. |

---

## 5. Decisiones de diseño que se mantienen

- **El harness no hace commit ni push.** Deja el diff para revisión humana.
- **La automejora no se autoaplica.** `evolve` propone; el humano decide.
- **La memoria es Markdown legible**, no una base de datos opaca.
- **Los tests del harness no dependen de red ni de modelos.**
- **Los guardrails son defensa en profundidad:** prompt + permisos de agente
  + escaneo de diff + verificación determinista.

---

## 6. Cómo verificar que esto funciona

```bash
cd /Users/mac/projects/harness
python3 -m unittest discover -s tests -v   # suite determinista
python3 harness.py check                   # configuración/CLIs
python3 harness.py audit harness           # scorecard
python3 harness.py run harness-sandbox --dry-run --yes
```

El flujo real se prueba con un repositorio de arena y una meta pequeña; el
harness deja traza, diff y actualiza instintos solo si la revisión y la
verificación pasan.

---

## 7. Recursos de Obsidian (kepano y `obsidian-skills`)

Revisados a partir de una lista que circuló por X (8 repos de Obsidian). No
todo es útil para el harness; esta es la evaluación real:

| Recurso | Qué es | Decisión |
| :--- | :--- | :--- |
| `kepano-obsidian` | bóveda personal del CEO de Obsidian (estructura y reglas) | Se toman ideas de convención (notas atómicas, propiedades); no se copia la bóveda. |
| `obsidian-skills` | skills de agente para Markdown, Bases, JSON Canvas, CLI, headless, Defuddle y Knap | Se adoptan **propiedades, tags, enlaces relativos y Bases** para las notas de corrida. No se instala como dependencia. |
| `Minimal` | tema visual | Cosmético; no afecta al harness. |
| `Importer` | migrar notas desde Notion/Evernote | Fuera de alcance. |
| `Web Clipper` | guardar páginas web como notas | Útil para investigación manual; no se integra. |
| `JSON Canvas` | lienzos infinitos en formato abierto | Candidato futuro: canvas del plan o del diff de una corrida. |
| `Obsidian Help` | documentación oficial dentro de la bóveda | No aporta al flujo. |
| `Sample Plugin` | plantilla de plugins | No se desarrollan plugins. |

### Qué se implementó

- **Una nota por corrida** en `Corridas/<repo>/<run_id>.md` con frontmatter
  (`repo`, `skill`, `preset`, `outcome`, `approved`, `verified`,
  `duration_s`, `files`, `tags`) y enlaces relativos a la meta y a los
  instintos del proyecto.
- **Una Base** (`Corridas.base`) con vistas “Todas”, “Fallidas” y “Por repo”,
  filtrada por el tag `harness/run`.
- **Backfill idempotente**: `harness.py backfill` genera notas para las trazas
  antiguas sin duplicar las existentes.
- Las notas se generan sin `yaml` ni Obsidian CLI: YAML válido emitido a mano
  y el mismo redactor que las trazas.
- Se descarta crear una nota por instinto: los instintos siguen siendo líneas
  atómicas dentro de un Markdown, más fáciles de auditar y editar a mano.
