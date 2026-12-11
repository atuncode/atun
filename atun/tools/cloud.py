"""cloud: look at and debug AWS / GCP / Azure / Terraform from the terminal.

Everything goes through the same permission gate as run_shell, so reading is free and anything that changes infrastructure asks. This tool
only builds READ commands (who am I, validate/plan, state, logs); apply/destroy/deploy go through run_shell with the usual approval.
`diagnose` turns the usual cloud errors (expired token, AccessDenied, state lock, API not enabled, "already exists"...) into the cause and the
next command to run; it is also added to the output of any failing aws/gcloud/terraform command in run_shell."""
import re
import shlex
import shutil
from typing import Callable, List, Optional

from langchain_core.tools import tool

from atun.runtime.session import Session
from atun.tools.clouddiag import diagnose, diagnosis_block  # noqa: F401
from atun.tools.shell import gated_run

TF_ACTIONS = {"validate": "terraform{chdir} validate -no-color", "plan": "terraform{chdir} plan -input=false -lock=false -no-color",
              "state": "terraform{chdir} state list", "output": "terraform{chdir} output -no-color", "providers": "terraform{chdir} providers",
              "workspace": "terraform{chdir} workspace show", "version": "terraform version"}

def _chdir(path: str) -> str:
    return f" -chdir={shlex.quote(path)}" if path and path != "." else ""


def build(action: str, provider: str = "", path: str = "", what: str = "", target: str = "", since: str = "1h", pattern: str = "",
          n: int = 50, have: Callable[[str], Optional[str]] = shutil.which) -> List[str]:
    """The (read-only) shell commands for one cloud action. ValueError for bad input."""
    q = shlex.quote
    if action == "whoami":
        cmds: List[str] = []
        if provider in ("", "aws") and have("aws"):
            cmds += ["aws sts get-caller-identity --output json", "aws configure list"]
        if provider in ("", "gcp", "gcloud") and have("gcloud"):
            cmds += ["gcloud config list --format='text(core.account,core.project,compute.region,compute.zone)'",
                     "gcloud auth list --format='value(account,status)'"]
        if provider in ("", "azure", "az") and have("az"):
            cmds += ["az account show --query '{name:name,id:id,tenant:tenantId,user:user.name,state:state}' -o json"]
        if provider in ("", "terraform", "tf") and (have("terraform") or have("tofu")):
            cmds += ["terraform version"]
        if not cmds:
            raise ValueError("none of aws, gcloud, az, terraform is installed on this machine (doctor shows what is missing)")
        return cmds
    if action == "plan" and provider in ("azure", "az"):
        if not target:
            raise ValueError("azure plan needs target= the resource group and path= the template (.bicep/.json): it runs `what-if`, which changes nothing")
        return [f"az deployment group what-if --resource-group {q(target)} --template-file {q(path)} --no-pretty-print"]
    if action == "tf":
        key = what or "validate"
        if key not in TF_ACTIONS:
            raise ValueError(f"tf needs what= one of {', '.join(TF_ACTIONS)} (apply/destroy are not offered here: use run_shell, it asks you first)")
        return [TF_ACTIONS[key].format(chdir=_chdir(path))]
    if action == "logs":
        if provider in ("azure", "az"):
            if not target:
                raise ValueError("azure logs needs target= (a resource group name for the Activity Log, or a full Log Analytics query with workspace= in `pattern` as the workspace id)")
            if target.lstrip().startswith(("union", "AzureActivity", "traces", "AppTraces", "Heartbeat", "Log", "Perf")) or "|" in target:
                if not pattern:
                    raise ValueError("a Log Analytics query needs pattern= the workspace GUID")
                return [f"az monitor log-analytics query -w {q(pattern)} --analytics-query {q(target)} -o table"]
            return [f"az monitor activity-log list --resource-group {q(target)} --offset {q(since)} --max-events {max(1, min(n, 200))} "
                    f"--query '[].{{time:eventTimestamp,op:operationName.localizedValue,status:status.value,by:caller}}' -o table"]
        if not target:
            raise ValueError("logs needs target= (AWS: a CloudWatch log group like /aws/lambda/NAME; GCP: a Cloud Logging filter like 'resource.type=cloud_run_revision severity>=ERROR')")
        if provider in ("gcp", "gcloud") or ("=" in target or " " in target):
            filt = target if not pattern else f'{target} AND textPayload:"{pattern}"'
            return [f"gcloud logging read {q(filt)} --freshness={q(since)} --limit={max(1, min(n, 200))} --format='value(timestamp,severity,textPayload,jsonPayload.message)'"]
        flt = f" --filter-pattern {q(pattern)}" if pattern else ""
        return [f"aws logs tail {q(target)} --since {q(since)} --format short{flt} | tail -n {max(1, min(n, 200))}"]
    raise ValueError(f"unknown action {action!r}; use whoami, tf, plan (azure what-if) or logs (or explain for an error text)")


def make_cloud_tools(sess: Session, hooked) -> list:
    @tool
    @hooked
    def cloud(action: str, provider: str = "", path: str = "", what: str = "", target: str = "", since: str = "1h", pattern: str = "",
              n: int = 50, text: str = "") -> str:
        """Debug AWS / GCP / Azure / Terraform. action: whoami (which account/project/subscription/identity the CLIs use: ALWAYS start here when something is denied or missing; provider aws|gcp|azure|terraform optional) | plan (provider=azure, target=resource group, path=template: what-if, changes nothing) | tf (what=validate|plan|state|output|providers|workspace|version, path=the terraform folder) | logs (target=CloudWatch log group, a GCP Cloud Logging filter, or (provider=azure) a resource group for the Activity Log; since=1h, pattern=ERROR, n) | explain (text=an error message: cause and next command). Read-only: to apply, destroy or deploy use run_shell (it asks first). Failing aws/gcloud/az/terraform commands in run_shell already get a [diagnosis]."""
        if action == "explain":
            return diagnosis_block(text).strip() or "no known cause for that text: read the error's own last lines (the part after 'Error:') and the resource address it names."
        try:
            cmds = build(action, provider, path, what, target, since, pattern, n)
        except ValueError as e:
            return f"error: {e}"
        parts = []
        for c in cmds:
            out = gated_run(sess, c, label=f"$ {c}")
            parts.append(out)
        joined = "\n".join(parts)
        return joined + (diagnosis_block(joined) if re.search(r"\[exit [1-9]|Error", joined) or action == "tf" else "")
    return [cloud]
