# swrap

Turns a plain shell script (`*.sw`) into a complete SLURM batch script and submits it.
Adds the `#SBATCH` preamble, ICON4Py environment variables, start/end timestamps and a
`sacct` job summary — so the template only contains the actual work.

## Usage

```bash
swrap SCRIPT [--backend=...] [--precision=...] [--dry_run] [--save] [-f/--force]
```

| Option | Values | Default |
| --- | --- | --- |
| `--backend` | `dace_cpu`, `dace_gpu`, `gtfn_cpu`, `gtfn_gpu` | `dace_cpu` |
| `--precision` | `single`, `mixed`, `double` | `double` |
| `--dry_run` | show generated script instead of submitting | off |
| `--save` | write the script as `<job-name>.slurm` | off |
| `--force` | skip confirmation prompts; **required without a terminal** (scripts, agents) | off |

**Requirement: [uv](https://docs.astral.sh/uv/)** (`curl -LsSf https://astral.sh/uv/install.sh | sh`).
`swrap.py` declares its Python (>= 3.10) and its only dependency (`click`) in an inline script header
(PEP 723); the `swrap` wrapper runs it with `uv run --script`, and uv builds and caches that small venv on
first use. No icon4py checkout and no uenv are needed to run swrap itself.

The job's uenv comes from `SBATCH_UENV` and `SBATCH_UENV_VIEW`. Each of these and `ICON4PY_PATH` is taken, in
decreasing priority, from the calling environment, from `machines/$CLUSTER_NAME.env`, or from the
generic default in `swrap` (`ICON4PY_PATH=$SCRATCH/icon4py` if that directory exists, `icon/26.7:rc1`, view `none`).
The machine is `$CLUSTER_NAME` (set on CSCS systems), else the short hostname up to the first `-`.
To support a new machine, add `machines/<cluster>.env` (copy one of the existing files). `ICON4PY_PATH` is exported into the job like
every `ICON4PY_*` variable; a template that needs another icon4py checkout sets `export ICON4PY_PATH=...`
in its body.

## Template format

Any line starting with `#SBATCH` or `#SWRAP_` is treated as preamble and moved to the top of
the generated script; everything else is kept verbatim as the job body.

- `#SBATCH --key=value` — overrides a default (see below).
- `#SWRAP_NO_BACKEND` — do not emit `BACKEND*` variables.
- `#SWRAP_NO_PRECISION` — do not emit `ICON4PY_FLOAT_PRECISION`.

## Defaults

Filled in only if not given in the template:

| Key | Default |
| --- | --- |
| `uenv` / `view` | `$SBATCH_UENV` / `$SBATCH_UENV_VIEW` (`none` disables `view`) |
| `job-name` | `<script stem>_<precision>_<backend>` |
| `output` / `error` | `<job-name>_%j.out` / `.err` |
| `time` | `00:30:00` |
| `nodes` / `ntasks` | `1` / `1` |
| `cpus-per-task` | `16` (gpu) / `64` (cpu) |
| `partition` | `$SWRAP_PARTITION_CPU` / `$SWRAP_PARTITION_GPU` from the machine file (unset: SLURM default) |
| `gres` | `gpu:1` for gpu backends |
| `account` | `$SWRAP_ACCOUNT` from the machine file (unset: none) |

Machine-file settings (all optional; the calling environment wins):

| Variable | Effect |
| --- | --- |
| `SWRAP_PARTITION_CPU` / `SWRAP_PARTITION_GPU` | default partition for cpu / gpu backends |
| `SWRAP_ACCOUNT` | default account |
| `SWRAP_SBATCH_ARGS` | extra `sbatch` command-line arguments (shell-quoted) |
| `SWRAP_UENV_PASSTHROUGH` | e.g. `ignore` (santis): passed as `--uenv-passthrough=...` only when the calling shell has a uenv loaded; sites that refuse sbatch from such a shell need it, older sbatch versions do not know the flag |
| `SWRAP_ICON4PY` | `0` for jobs that are not icon4py runs: no `BACKEND*`, `ICON4PY_FLOAT_PRECISION` or other `ICON4PY_*` lines, and no `ICON4PY_PATH` default |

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
