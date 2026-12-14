# swrap

Turns a plain shell script (`*.sw`) into a complete SLURM batch script and submits it.
Adds the `#SBATCH` preamble, ICON4Py environment variables, start/end timestamps and a
`sacct` job summary — so the template only contains the actual work.

## Usage

```bash
swrap SCRIPT [KEY=VALUE ...] [--backend=...] [--precision=...] [--dry_run] [--save] [-f/--force]
```

| Option | Values | Default |
| --- | --- | --- |
| `--backend` | `dace_cpu`, `dace_gpu`, `gtfn_cpu`, `gtfn_gpu` | `dace_cpu` |
| `--precision` | `single`, `mixed`, `double` | `double` |
| `--dry_run` | show generated script instead of submitting | off |
| `KEY=VALUE` | job variables, see [Job variables](#job-variables) | none |
| `--save` | write the script as `<script stem>[_<precision>][_<backend>].slurm` (one file per template: job variables do not change the name) | off |
| `--force` | skip confirmation prompts; **required without a terminal** (scripts, agents) | off |

## Install

**Requirement: [uv](https://docs.astral.sh/uv/)** (`curl -LsSf https://astral.sh/uv/install.sh | sh`). swrap
itself needs Python >= 3.10 and `click`; uv provides both, so no icon4py checkout and no uenv are needed to run it.

- **As a command** (recommended): `uv tool install git+https://github.com/starkphi/swrap` puts `swrap` on PATH
  (`~/.local/bin`); update with `uv tool upgrade swrap`. A local checkout: `uv tool install <checkout>`.
- **From a checkout**: run `<checkout>/swrap`. The wrapper calls `uv run --project <checkout> --locked swrap`,
  which builds `<checkout>/.venv` from `uv.lock` on first use.
- **Reproducible**: `uv.lock` pins the dependencies; `--locked` refuses to run if `pyproject.toml` and the lock
  disagree (after changing dependencies: `uv lock`, commit both). The first run needs network access (uv may
  download a Python and `click`; login nodes have it, compute nodes may not), later runs use uv's cache. Where the
  home quota is tight (e.g. santis), point `UV_CACHE_DIR` at scratch.

## Machine files

The machine is `$CLUSTER_NAME` (set on CSCS systems), else the short hostname up to the first `-`. Its settings come
from `src/swrap/machines/<cluster>.env` (shipped) and then `~/.config/swrap/machines/<cluster>.env` (yours, overrides
the shipped values; `$XDG_CONFIG_HOME` is honoured). Format: `KEY=value` per line, `#` comments. **A variable already
set in the calling environment wins over both.** To support a new machine, copy one of the shipped files.

`SBATCH_UENV` / `SBATCH_UENV_VIEW` give the job's uenv (no file: no `--uenv` line, view `none`). `ICON4PY_PATH`
defaults to `$SCRATCH/icon4py` if that directory exists; it is exported into the job like every `ICON4PY_*` variable,
and a template that needs another icon4py checkout sets `export ICON4PY_PATH=...` in its body.

## Template format

Any line starting with `#SBATCH` or `#SWRAP_` is treated as preamble and moved to the top of
the generated script; everything else is kept verbatim as the job body.

- `#SBATCH --key=value` — overrides a default (see below).
- `#SWRAP_NO_BACKEND` — do not emit `BACKEND*` variables.
- `#SWRAP_NO_PRECISION` — do not emit `ICON4PY_FLOAT_PRECISION`.
- `#SWRAP_NO_ICON4PY` — not an icon4py job: as `SWRAP_ICON4PY=0` (no `BACKEND*` or `ICON4PY_*` lines), for this template.
- `#SWRAP_NO_UENV` — no `--uenv`/`--view` lines, and `SBATCH_UENV`/`SBATCH_UENV_VIEW` are not passed to sbatch: for jobs
  that start their uenv themselves (e.g. `uenv run` per rank). An `#SBATCH --uenv`/`--view` line with it is an error.

If the same option is given twice, the later line wins. Valueless options (`#SBATCH --exclusive`) are kept as they are.

## Job variables

`KEY=VALUE` arguments after the script (KEY a shell identifier) parameterise one template for many jobs:

```bash
swrap run_kenda.sw ARM=acc NML=kenda001 WORK=8 -f
```

- In the job, each becomes `export KEY='VALUE'` (written into the generated script, after the preamble).
- In `#SBATCH` lines, `${KEY}` is replaced by its value and `${KEY:-default}` falls back to `default`; a `${KEY}`
  without a default and without a value is an error. Only job variables are used here, never the calling
  environment, so the same command produces the same preamble on every machine.
- `#SBATCH[KEY=VALUE] --option=...` applies only if job variable `KEY` is `VALUE`; combined with "later line wins",
  a template carries its own variants:

```bash
#SBATCH --job-name=kenda_${ARM}_w${WORK:-4}
#SBATCH --nodes=1
#SBATCH --ntasks=6
#SBATCH[WORK=8] --nodes=2
#SBATCH[WORK=8] --ntasks=10
```

## Defaults

Filled in only if not given in the template:

| Key | Default |
| --- | --- |
| `uenv` / `view` | `$SBATCH_UENV` / `$SBATCH_UENV_VIEW` (`none` disables `view`) |
| `job-name` | `<script stem>_<precision>_<backend>` |
| `output` / `error` | `<job-name>_%j.out` / `.err` |
| `time` | `00:30:00` |
| `nodes` / `ntasks` | `1` / `1` |
| `cpus-per-task` | `$SWRAP_CPUS_PER_TASK_GPU` / `$SWRAP_CPUS_PER_TASK_CPU` from the machine file (unset: `16` / `64`); `auto`, see below |
| `partition` | `$SWRAP_PARTITION_CPU` / `$SWRAP_PARTITION_GPU` from the machine file (unset: SLURM default) |
| `gres` | `gpu:1` for gpu backends |
| `account` | `$SWRAP_ACCOUNT` from the machine file (unset: none) |

Further machine-file settings (all optional; the calling environment wins):

| Variable | Effect |
| --- | --- |
| `SWRAP_PARTITION_CPU` / `SWRAP_PARTITION_GPU` | default partition for cpu / gpu backends |
| `SWRAP_ACCOUNT` | default account |
| `SWRAP_SBATCH_ARGS` | extra `sbatch` command-line arguments (shell-quoted) |
| `SWRAP_UENV_PASSTHROUGH` | e.g. `ignore` (santis): passed as `--uenv-passthrough=...` only when the calling shell has a uenv loaded; sites that refuse sbatch from such a shell need it, older sbatch versions do not know the flag |
| `SWRAP_CPUS_PER_TASK_CPU` / `_GPU` | default `--cpus-per-task` for cpu / gpu backends |
| `SWRAP_CPUS_PER_NODE` | SLURM CPUs per node, used by `--cpus-per-task=auto` |
| `SWRAP_CPUS_PER_NODE_<PARTITION>` | the same for one partition (name upper-case, non-alphanumerics as `_`), e.g. `SWRAP_CPUS_PER_NODE_POSTPROC` |
| `SWRAP_ICON4PY` | `0` for jobs that are not icon4py runs: no `BACKEND*`, `ICON4PY_FLOAT_PRECISION` or other `ICON4PY_*` lines, and no `ICON4PY_PATH` default |

`#SBATCH --cpus-per-task=auto` (in a template, or as the machine default) is replaced by the partition's CPUs per node
divided by the tasks per node (`--ntasks-per-node`, else `ntasks / nodes` rounded up), rounded down. On santis
(288 CPUs) 6 tasks per node give 48, 5 give 57.

Site settings are `SWRAP_*`, not `SBATCH_*` variables: sbatch reads `SBATCH_PARTITION` / `SBATCH_ACCOUNT` itself,
and those would override a template's own `#SBATCH` lines.

## Output and exit codes

On success swrap prints sbatch's `Submitted batch job <id>` on **stdout**; its other messages go to stderr.
Exit codes: 0 submitted (or dry run); sbatch's code if the submission fails; 127 no `sbatch` on PATH;
2 no terminal and no `-f` (nothing is asked, nothing submitted). At a terminal, an empty answer to
"Run script?" submits.

## Precision resolution

In decreasing priority: `--precision` argument → existing `ICON4PY_FLOAT_PRECISION` env var →
`ICON4PY_FLOAT_PRECISION=...` line in the template (which is removed from the body) →
`double`.

All `ICON4PY_*` environment variables of the calling shell are exported into the job, together
with `BACKEND`, `BACKEND_NAME` and `BACKEND_XPU`.

## Example

```bash
swrap nox.sw --backend=dace_cpu --precision=single --save -f
```
generates and submits `nox_single_dace_cpu.slurm`.


```bash
swrap nox.sw --backend=dace_cpu --precision=single --save --dry_run
```
shows a preview of the slurm script and asks before saving the slurm script.
