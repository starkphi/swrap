import os
import pathlib
import re
import shlex
import socket
from importlib import resources
import subprocess
import sys
import tempfile
import textwrap

import click

import logging
import io


def get_logger_incl_getter():
    log = logging.getLogger(__name__)
    log.setLevel(logging.INFO)
    log.propagate = False

    formatter = logging.Formatter("%(message)s")

    # Print to terminal
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    # Store in memory
    string_handler = StringHandler()
    string_handler.setFormatter(formatter)

    log.addHandler(console_handler)
    log.addHandler(string_handler)
    return log, string_handler.get_string

class StringHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.output = io.StringIO()

    def emit(self, record):
        message = self.format(record)
        self.output.write(message + "\n")

    def get_string(self):
        return self.output.getvalue()

    def close(self):
        self.output.close()
        super().close()

log, get_log_history = get_logger_incl_getter()

# Used where a machine has no file (or does not set a value). No uenv: that is site-specific.
GENERIC_DEFAULTS = {"SBATCH_UENV": "", "SBATCH_UENV_VIEW": "none", "SWRAP_ICON4PY": "1",
                    "SWRAP_CPUS_PER_TASK_GPU": "16", "SWRAP_CPUS_PER_TASK_CPU": "64"}


def parse_env_file(text: str) -> dict:
    """KEY=value per line; '#' comments, optional 'export ', optional quotes."""
    settings = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep or not key.strip().isidentifier():
            raise ValueError(f"machine file: cannot read line '{raw}' (expected KEY=value)")
        value = value.strip()
        if value[:1] in "\"'" and value[:1] and value.endswith(value[0]) and len(value) > 1:
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].rstrip()
        settings[key.strip()] = value
    return settings


def machine_files(cluster: str) -> list:
    """Packaged file first, then the user's override (~/.config/swrap/machines/<cluster>.env)."""
    config_home = pathlib.Path(os.environ.get("XDG_CONFIG_HOME") or pathlib.Path.home() / ".config")
    return [resources.files("swrap") / "machines" / f"{cluster}.env",
            config_home / "swrap" / "machines" / f"{cluster}.env"]


def load_machine_settings() -> None:
    """Fill os.environ with the machine's defaults; a variable already set in the environment wins."""
    cluster = os.environ.get("CLUSTER_NAME") or socket.gethostname().split(".")[0].split("-")[0]
    settings, found = dict(GENERIC_DEFAULTS), []
    for f in machine_files(cluster):
        if f.is_file():
            settings.update(parse_env_file(f.read_text()))
            found.append(str(f))
    if not found:
        log.warning(f"swrap: no machine file for '{cluster}' (packaged or ~/.config/swrap/machines/), using generic defaults")
    for key, value in settings.items():
        os.environ.setdefault(key, value)
    if os.environ["SWRAP_ICON4PY"] != "0" and not os.environ.get("ICON4PY_PATH"):
        default = pathlib.Path(os.environ.get("SCRATCH") or "/nonexistent") / "icon4py"
        if default.is_dir():
            os.environ["ICON4PY_PATH"] = str(default)

def parse_job_vars(assignments) -> dict:
    """Job variables from the command line: KEY=VALUE (KEY a shell identifier)."""
    job_vars = {}
    for a in assignments:
        key, sep, value = a.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise click.BadParameter(f"'{a}': job variables are KEY=VALUE, KEY a shell identifier")
        job_vars[key] = value
    return job_vars


_VAR_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_CONDITION = re.compile(r"^#SBATCH\[([A-Za-z_][A-Za-z0-9_]*)=([^\]]*)\]")


def resolve_sbatch_line(line: str, job_vars: dict):
    """'#SBATCH[KEY=VAL] ...' applies only if job variable KEY is VAL (else None); then ${KEY} / ${KEY:-default}
    are replaced from the job variables (not from the environment: the line must read the same on every machine)."""
    m = _CONDITION.match(line)
    if m:
        if job_vars.get(m.group(1)) != m.group(2):
            return None
        line = "#SBATCH" + line[m.end():]

    def sub(ref):
        key, default = ref.group(1), ref.group(2)
        if key in job_vars:
            return job_vars[key]
        if default is not None:
            return default
        raise click.UsageError(f"'{line}': job variable {key} not given (pass {key}=... or write ${{{key}:-default}})")
    return _VAR_REF.sub(sub, line)


class SlurmScript:
    def __init__(self, script_path, backend, precision, is_dryrun, job_vars=None):
        self.job_vars = dict(job_vars or {})
        self.backend = backend
        self.backend_name, self.backend_xpu = backend.split("_")
        self.precision = precision
        self.script_path = pathlib.Path(script_path)
        assert self.script_path.is_file()
        with open(self.script_path, "r") as file:
            self.raw_script = file.read()

        self.slurm_script = ""
        self.build_slurm_script()

    def prep_preamble_and_body(self) -> tuple[str, str]:
        reg_lines, preamble_lines = [],[]
        [(reg_lines, preamble_lines)[line[:7] in ["#SBATCH","#SWRAP_"]].append(line) for line in self.raw_script.split("\n")]
        preamble_lines = [l for l in (resolve_sbatch_line(l, self.job_vars) if l.startswith("#SBATCH") else l
                                      for l in preamble_lines) if l is not None]
        shebang = "#!/bin/bash" if reg_lines[0][:3] != "#!/" else reg_lines.pop(0)
        body = "\n".join(reg_lines)

        sbatch_lines = self.extract_swrap_and_env_vars(preamble_lines)

        self.jobname_default = self.script_path.stem + (f"_{self.precision}" if self.precision != "NO" else "") + (f"_{self.backend}" if self.backend != "NO" else "")

        sbatch_dict = self.dict_from_sbatch_lines(sbatch_lines)
        sbatch_combined = self.set_defaults(sbatch_dict)
        sbatch_block = self.make_sbatch_block(sbatch_combined)
        icon4py_env_vars = self.get_icon4py_env_vars()
        self.jobname = str(sbatch_combined["job-name"])
        preamble = shebang + "\n" + sbatch_block + "\n"*3 + icon4py_env_vars + self.get_job_var_exports()

        return preamble, body

    def extract_swrap_and_env_vars(self, preamble_lines: list[str]) -> list[str]:
        self.no_icon4py = self.no_uenv = False
        for k in range(len(preamble_lines), 0, -1):
            if "SWRAP" in preamble_lines[k-1]:
                var = preamble_lines.pop(k-1)
                match var[7:]:
                    case "NO_PRECISION":
                        self.precision = "NO"
                    case "NO_BACKEND":
                        self.backend = "NO"
                    case "NO_ICON4PY":   # as SWRAP_ICON4PY=0, for this template
                        self.no_icon4py = True
                    case "NO_UENV":      # the job starts its uenv itself (e.g. per rank): no --uenv/--view
                        self.no_uenv = True
                    case _:
                        raise ValueError(f"Preamble comment '{var}' not configured.")

        if self.no_icon4py or os.environ.get("SWRAP_ICON4PY", "1") == "0":   # not an icon4py job: no backend/precision/ICON4PY_* lines
            self.precision = self.backend = "NO"
            self.icon_env_vars = {}
        else:
            self.icon_env_vars: dict = self.extract_env_vars_and_decide_precision()
        return preamble_lines

    def dict_from_sbatch_lines(self, lines):
        """'#SBATCH --key=value' -> {key: value}; a later line for the same key wins; '--flag' alone -> {flag: None}."""
        sbatch_dict = {}
        for line in lines:
            opt = line[len("#SBATCH"):].strip()
            if not opt.startswith("--"):
                raise ValueError(f"'{line}': only long options (#SBATCH --key=value) are supported")
            key, sep, value = opt[2:].partition("=")
            sbatch_dict.pop(key, None)   # re-insert: the block keeps the template's order of last definitions
            sbatch_dict[key] = value if sep else None
        return sbatch_dict

    def set_defaults(self, sbatch_dict: dict):
        if self.no_uenv:
            if "uenv" in sbatch_dict or "view" in sbatch_dict:
                raise ValueError("#SWRAP_NO_UENV and an #SBATCH --uenv/--view line contradict each other")
            # sbatch reads SBATCH_UENV / SBATCH_UENV_VIEW from the environment itself: drop them for the submit too
            os.environ.pop("SBATCH_UENV", None)
            os.environ.pop("SBATCH_UENV_VIEW", None)
        elif os.environ.get("SBATCH_UENV"):
            sbatch_dict.setdefault("uenv", os.environ["SBATCH_UENV"])
        view_from_env_var = os.environ.get("SBATCH_UENV_VIEW")
        if view_from_env_var == "none":
            os.environ.pop("SBATCH_UENV_VIEW", None)
        elif view_from_env_var is not None:
            sbatch_dict.setdefault("view", view_from_env_var)
        sbatch_dict.setdefault("job-name", self.jobname_default)
        sbatch_dict.setdefault("output", sbatch_dict["job-name"] + "_%j.out")
        sbatch_dict.setdefault("error", sbatch_dict["job-name"] + "_%j.err")
        sbatch_dict.setdefault("time", "00:30:00")
        sbatch_dict.setdefault("nodes", 1)
        sbatch_dict.setdefault("ntasks", 1)
        sbatch_dict.setdefault("cpus-per-task", os.environ.get(f"SWRAP_CPUS_PER_TASK_{self.backend_xpu.upper()}",
                                                               GENERIC_DEFAULTS[f"SWRAP_CPUS_PER_TASK_{self.backend_xpu.upper()}"]))


        if self.backend_xpu not in ("cpu", "gpu"):
            raise ValueError(f"'{self.backend_xpu}' is no valid processing unit.")
        # Site settings come from machines/<cluster>.env (SWRAP_*, not SBATCH_*: sbatch reads those
        # itself and they would override the template's own #SBATCH lines). Unset = SLURM's default.
        partition = os.environ.get(f"SWRAP_PARTITION_{self.backend_xpu.upper()}", "")
        if partition:
            sbatch_dict.setdefault("partition", partition)
        if self.backend_xpu == "gpu":
            sbatch_dict.setdefault("gres", "gpu:1")
        account = os.environ.get("SWRAP_ACCOUNT", "")
        if account:
            sbatch_dict.setdefault("account", account)
        if str(sbatch_dict["cpus-per-task"]) == "auto":
            sbatch_dict["cpus-per-task"] = self.auto_cpus_per_task(sbatch_dict)
        return sbatch_dict

    @staticmethod
    def auto_cpus_per_task(sbatch_dict: dict) -> int:
        """--cpus-per-task=auto: the partition's SLURM CPUs per node (SWRAP_CPUS_PER_NODE_<PARTITION>, else
        SWRAP_CPUS_PER_NODE, from the machine file) divided by the tasks per node (--ntasks-per-node, else
        ntasks / nodes rounded up)."""
        partition = str(sbatch_dict.get("partition") or "")
        part_key = "SWRAP_CPUS_PER_NODE_" + re.sub(r"[^A-Za-z0-9]", "_", partition).upper() if partition else ""
        per_node = (os.environ.get(part_key) if part_key else None) or os.environ.get("SWRAP_CPUS_PER_NODE")
        if not per_node:
            raise click.UsageError("--cpus-per-task=auto needs SWRAP_CPUS_PER_NODE (or "
                                   f"{part_key or 'SWRAP_CPUS_PER_NODE_<PARTITION>'}) in the machine file")
        try:
            per_node = int(per_node)
            if sbatch_dict.get("ntasks-per-node") is not None:
                tasks = int(sbatch_dict["ntasks-per-node"])
            else:
                nodes = int(sbatch_dict.get("nodes", 1))
                tasks = -(-int(sbatch_dict.get("ntasks", 1)) // nodes)
        except ValueError as e:
            raise click.UsageError(f"--cpus-per-task=auto needs integer nodes/ntasks(-per-node) and CPUs per node: {e}")
        if not 1 <= tasks <= per_node:
            raise click.UsageError(f"--cpus-per-task=auto: {tasks} tasks per node, {per_node} CPUs per node")
        log.info(f"cpus-per-task=auto: {per_node} CPUs per node / {tasks} tasks per node = {per_node // tasks}")
        return per_node // tasks

    def make_sbatch_block(self, sbatch_dict: dict) -> str:
        return "\n".join(["#SBATCH --" + key + ("" if value is None else "=" + str(value)) for (key,value) in sbatch_dict.items()])

    def get_job_var_exports(self) -> str:
        if not self.job_vars:
            return ""
        lines = ["# job variables (swrap command line)"] + [f"export {k}={shlex.quote(v)}" for k, v in self.job_vars.items()]
        return "\n".join(lines) + "\n"*2

    def extract_env_vars_and_decide_precision(self) -> dict:
        env_var_name = "ICON4PY_FLOAT_PRECISION"
        env_dict = {key: val for key,val in os.environ.items() if key.startswith("ICON4PY_") or key == "CUDAARCHS"}

        lines = self.raw_script.splitlines()
        float_precision_line = ""
        for i, line in enumerate(lines):
            if (env_var_name + "=") in line:
                float_precision_line = lines.pop(i)
                self.raw_script = "\n".join(lines)
                break

        if self.precision:
            if env_var_name in env_dict or float_precision_line:
                log.info(f"rem: precision '{self.precision}' from command line argument overwrites existing env var or setting env vars in template script")
        elif env_var_name in env_dict:
            self.precision = env_dict[env_var_name]
            if float_precision_line:
                log.info(f"rem: existing env var ICON4PY_FLOAT_PRECISION={self.precision} from command line argument overwrites vars in template script")
        elif float_precision_line:
            start_prec_str = float_precision_line.find(env_var_name) + len(env_var_name) + 1
            self.precision = float_precision_line[start_prec_str:].replace('"','')
        else:
            self.precision = "double"
            log.info("rem: no precision setting provided nor found in env var or file -> set default: 'double'")
        if self.precision != "NO":
            env_dict[env_var_name] = self.precision
        elif env_var_name in env_dict:
            del env_dict[env_var_name]
        return env_dict

    def get_icon4py_env_vars(self) -> str:
        # env_dict = os.environ.copy()
        # log.info("####")
        # log.info("\n".join([f"{key}: {val}" for key,val in env_dict.items() if "ICON4PY" in key]))
        # log.info("####")
        # if "ICON4PY_FLOAT_PRECISION" in env_dict.keys() and env_dict['ICON4PY_FLOAT_PRECISION'] != self.precision:
        #     log.info(f"Ignoring the 'ICON4PY_FLOAT_PRECISION={env_dict['ICON4PY_FLOAT_PRECISION']}' environment variable.", end=" ")
        #     env_dict['ICON4PY_FLOAT_PRECISION'] = self.precision
        #     log.info(f"Stick to swrap argument. -> 'ICON4PY_FLOAT_PRECISION={self.precision}'")

        # lines = [key + "=" + val for key,val in env_dict.items() if "ICON4PY" in key]
        lines = ["export " + key + "=" + val for key,val in self.icon_env_vars.items() if key.startswith("ICON4PY_")]
        if self.backend != "NO":
            lines += [f"BACKEND={self.backend}", f"BACKEND_NAME={self.backend_name}", f"BACKEND_XPU={self.backend_xpu}"]
        if lines:
            return "\n".join(lines) + "\n"*2
        else:
            return ""

    def build_slurm_script(self) -> str:


        
        log.info("Build slurm script")
        preamble, body = self.prep_preamble_and_body()

        with_msg = []
        for attr in ["backend", "precision"]:
            val = getattr(self, attr)
            if val != "NO":
                with_msg.append(f" {attr}={val} ")
        with_msg = "and".join(with_msg)
        with_msg = "with" + with_msg if with_msg else ""

        begin_msg = rf"""printf '%s\n%s\n' "This script was generated from: {self.script_path.name} {with_msg}" "Start script - $(date '+%d.%m.%Y %H:%M:%S')" | tee -a /dev/stderr    # write to both outputs""" + "\n"*3


        job_summary = textwrap.dedent(r"""
            status=$?

            # errors occured?
            if [[ $status -ne 0 ]]; then
                printf '\n\n\n%s\n\n' '** Exited with error. **' | tee -a /dev/stderr
            fi

            # job time summary
            if [ -n "$SLURM_JOB_ID" ]; then
                sacct -j $SLURM_JOB_ID --format=JobID,JobName,Elapsed,MaxRSS,State
                echo ""
            fi

            # end time to both outputs
            printf '\n%s\n' "Job completed  - $(date '+%d.%m.%Y %H:%M:%S')" | tee -a /dev/stderr
        """)

        self.slurm_script = preamble + begin_msg + body + job_summary
        return self.slurm_script

    @staticmethod
    def sbatch_args() -> list[str]:
        """Extra sbatch command-line arguments from the machine file."""
        args = shlex.split(os.environ.get("SWRAP_SBATCH_ARGS", ""))
        # Some sites refuse sbatch from a shell with a uenv loaded unless told what to do with it
        # (CSCS "passthrough"); only add the flag then, since older sbatch versions do not know it.
        passthrough = os.environ.get("SWRAP_UENV_PASSTHROUGH", "")
        if passthrough and (os.environ.get("UENV_MOUNT_LIST") or os.environ.get("UENV_VIEW")):
            args.append(f"--uenv-passthrough={passthrough}")
        return args

    def submit_script(self) -> int:
        """Submit; print sbatch's 'Submitted batch job <id>' on stdout. Returns 0 or a non-zero exit code."""
        if not self.slurm_script:
            self.build_slurm_script()
        try:
            with tempfile.NamedTemporaryFile(mode="w", suffix=".slurm") as f:
                f.write(self.slurm_script)
                f.flush()

                cmd = ["sbatch", *self.sbatch_args(), f.name]
                if len(cmd) > 2:
                    log.info("sbatch " + shlex.join(cmd[1:-1]))
                result = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    check=True,
                )
        except FileNotFoundError:
            log.error("sbatch submission failed: no 'sbatch' on PATH.")
            return 127
        except subprocess.CalledProcessError as error:
            log.error("sbatch submission failed.")
            log.error(f"Exit code: {error.returncode}")
            log.error(f"Error: {error.stderr.strip()}")
            return error.returncode or 1

        click.echo(result.stdout.strip())
        return 0

    def save(self):
        derived_name = self.jobname_default + ".slurm"
        with open(derived_name, "w") as f:
            f.write(self.slurm_script)
        log.info(f"Saved script to '{derived_name}'")

@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.argument("scriptname")
@click.argument("job_vars", nargs=-1, metavar="[KEY=VALUE]...")
@click.option(
    "--precision",
    default="",
    type=click.Choice(["single", "mixed", "double", ""]),
    help="The floating-point precision to use, default=double.",
)
@click.option(
    "--backend",
    default="dace_cpu",
    type=click.Choice(["dace_cpu", "dace_gpu", "gtfn_cpu", "gtfn_gpu"]),
    help="The GT4Py backend to use, default=dace_cpu.",
)
@click.option(
    "--dry_run",
    is_flag=True,
    default=False,
    help="With this marker set, the generated script is shown.",
)
@click.option(
    "--save",
    is_flag=True,
    default=False,
    help="With this marker set, the generated script is saved to disk.",
)
@click.option(
    "-f",
    "--force",
    is_flag=True,
    default=False,
    help="Skip all confirmation prompts.",
)
def main(
    scriptname: str,
    job_vars: tuple,
    backend: str,
    precision: str,
    dry_run: bool,
    save: bool,
    force: bool
):
    load_machine_settings()

    # Without a terminal nobody can answer a prompt: anything that would ask needs -f.
    if not force and not sys.stdin.isatty() and (save or not dry_run):
        log.error("swrap: no terminal to confirm on; use -f to submit (or to save a dry run) without asking.")
        sys.exit(2)

    sls = SlurmScript(scriptname, backend, precision, dry_run, parse_job_vars(job_vars))

    collected_logs=get_log_history()
    str_for_pager = collected_logs + f"{'#'*10} begin slurm script:{'#'*10}\n\n" + sls.slurm_script

    if dry_run:
        if save and force:
            sls.save()
            return
        click.echo_via_pager(str_for_pager)
        if save:
            in_str = input("Ok with that? [y]\n")
            if not "y" in in_str and in_str != "":
                log.info("Not saved.")
            else:
                sls.save()
    else:
        do_run = force
        if not force:
            in_str = input("Run script? [y]/p (preview)\n")
            if "y" in in_str or in_str == "":
                do_run = True
            elif "p" in in_str:
                click.echo_via_pager(sls.slurm_script)
                in_str = input("Run script? [y]\n")
                if "y" in in_str or in_str == "":
                    do_run = True

        if do_run:
            rc = sls.submit_script()
            if save:
                sls.save()
            sys.exit(rc)
        else:
            log.info("Not run.")





if __name__ == "__main__":
    main()
