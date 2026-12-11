"""cloud: read-only AWS/GCP/Terraform commands behind the normal permission gate, and plain-words causes for the usual errors."""
import pytest

from atun.runtime.session import Session
from atun.security.permissions import ALLOW, classify
from atun.tools import cloud as C
from atun.tools import clouddiag as D
from atun.tools.registry import make_tools


@pytest.mark.parametrize("text,needle", [
    ("An error occurred (ExpiredToken) when calling the GetCallerIdentity operation: The security token included in the request is expired", "login expired"),
    ("Error: Error acquiring the state lock\nLock Info:\n  ID: 1234", "force-unlock"),
    ("An error occurred (AccessDenied) when calling the PutObject operation", "IAM refuses"),
    ("ERROR: (gcloud.run.deploy) PERMISSION_DENIED: Permission 'run.services.create' denied", "GCP IAM"),
    ("Error 403: Cloud Run Admin API has not been used in project 123 before or it is disabled (SERVICE_DISABLED)", "gcloud services enable"),
    ("Error: creating S3 Bucket: BucketAlreadyOwnedByYou", "import it"),
    ("Error: Inconsistent dependency lock file", "terraform init"),
    ("Error: No valid credential sources found", "No credentials"),
    ("Plan: 2 to add, 1 to change, 3 to destroy.", "DESTROYS 3"),
])
def test_the_usual_errors_are_explained(text, needle):
    assert needle in " ".join(D.diagnose(text))


def test_unknown_text_has_no_invented_diagnosis():
    assert D.diagnose("everything is fine") == []
    assert D.diagnose("Plan: 1 to add, 0 to change, 0 to destroy.") == []


def test_a_failing_cloud_command_in_run_shell_gets_the_diagnosis_and_others_do_not():
    failed = "[exit 255]\nAn error occurred (ExpiredToken) when calling x"
    assert "[diagnosis]" in D.add_diagnosis("aws s3 ls", failed)
    assert "[diagnosis]" in D.add_diagnosis("cd infra && terraform plan", "[exit 1]\nError acquiring the state lock")
    assert D.add_diagnosis("ls", failed) == failed                      # not a cloud command
    assert D.add_diagnosis("aws s3 ls", "[exit 0]\nExpiredToken in a file name") == "[exit 0]\nExpiredToken in a file name"


def test_every_command_the_tool_builds_is_read_only_by_the_permission_policy():
    have = lambda p: "/usr/bin/" + p  # noqa: E731
    cmds = C.build("whoami", have=have)
    for what in C.TF_ACTIONS:
        cmds += C.build("tf", what=what, path="infra")
    cmds += C.build("logs", target="/aws/lambda/x", pattern="ERROR")
    cmds += C.build("logs", provider="gcp", target="resource.type=cloud_run_revision severity>=ERROR")
    for c in cmds:
        cmd = c.split(" | ")[0]                                          # (the `| tail` part is a plain filter)
        assert classify(cmd)[0] == ALLOW, c


def test_bad_input_is_explained_not_executed():
    with pytest.raises(ValueError, match="apply/destroy are not offered"):
        C.build("tf", what="apply")
    with pytest.raises(ValueError, match="needs target"):
        C.build("logs")
    with pytest.raises(ValueError, match="none of aws"):
        C.build("whoami", have=lambda p: None)


def test_the_tool_is_registered_and_explain_works_without_any_cli(tmp_path):
    tools = {t.name: t for t in make_tools(Session(root=tmp_path, mode="auto"))}
    assert "cloud" in tools
    assert "force-unlock" in tools["cloud"].invoke({"action": "explain", "text": "Error acquiring the state lock"})
    assert "no known cause" in tools["cloud"].invoke({"action": "explain", "text": "all good"})
    assert tools["cloud"].invoke({"action": "tf", "what": "apply"}).startswith("error:")


def test_azure_permissions_read_free_changes_ask():
    from atun.security.permissions import ALLOW, ASK, classify
    for c in ("az vm list -o table", "az group show -n x", "az account show", "az monitor activity-log list -g r",
              "az deployment group what-if -g r --template-file m.bicep", "az rest --url https://management.azure.com/x"):
        assert classify(c)[0] == ALLOW, c
    for c in ("az vm delete -n x -g y", "az deployment group create -g r", "az login", "az webapp restart -n a", "az rest --method post --url u",
              "az keyvault secret show --name a --vault-name v", "az storage account keys list -n x", "az account get-access-token"):
        assert classify(c)[0] == ASK, c


def test_azure_cloud_actions_and_diagnosis():
    from atun.tools.cloud import build
    from atun.tools.clouddiag import diagnose
    have = lambda p: "/usr/bin/az" if p == "az" else None
    assert build("whoami", "azure", have=have)[0].startswith("az account show")
    assert "what-if" in build("plan", "azure", path="main.bicep", target="rg1")[0]
    assert "activity-log" in build("logs", "azure", target="rg1")[0]
    assert any("az login" in d for d in diagnose("AADSTS700082: The refresh token has expired"))
    assert any("RBAC" in d for d in diagnose("(AuthorizationFailed) The client does not have authorization to perform action"))
    assert any("provider is not registered" in d for d in diagnose("MissingSubscriptionRegistration: The subscription is not registered"))


def test_aws_credentials_ask_and_logs_insights_is_free():
    from atun.security.permissions import ALLOW, ASK, classify
    assert classify("aws ecr get-login-password")[0] == ASK
    assert classify("aws ecr get-authorization-token")[0] == ASK
    assert classify("aws logs start-query --log-group-name g --query-string q")[0] == ALLOW
    assert classify("aws ecs describe-services --cluster c --services s")[0] == ALLOW
    assert classify("aws ecs update-service --cluster c --service s --force-new-deployment")[0] == ASK
