"""Plain-words causes for the usual AWS / GCP / Terraform errors (pure text: no tools, no shell). Used by the cloud tool and by run_shell."""
import re
from typing import List, Tuple

CLOUD_WORDS = re.compile(r"\b(aws|gcloud|gcp|google cloud|terraform|tofu|cloudwatch|cloudformation|iam|ec2|s3 bucket|eks|gke|lambda|"
                         r"cloud ?run|cloud ?build|terragrunt|tfstate|azure|az login|bicep|arm template|resource group|subscription)\b", re.I)

# (pattern, cause and next step). The first lines are the most specific; several can match.
RULES: List[Tuple[str, str]] = [
    (r"ExpiredToken|security token included in the request is expired|token has expired|SSO session .* expired|Token has been expired",
     "The login expired. AWS: `aws sso login --profile NAME` (or refresh the keys); check which profile is active (`AWS_PROFILE`). GCP: `gcloud auth login` and `gcloud auth application-default login`."),
    (r"InvalidClientTokenId|SignatureDoesNotMatch|AuthFailure|The security token included in the request is invalid",
     "The keys are wrong or were rotated, or environment variables (AWS_ACCESS_KEY_ID...) override the profile you meant. Run `cloud whoami` and compare the account."),
    (r"Unable to locate credentials|NoCredentialProviders|No valid credential sources|could not find default credentials|Could not load the default credentials|"
     r"Application Default Credentials",
     "No credentials are visible to this command. AWS: `aws configure` / `aws sso login` / set AWS_PROFILE. GCP: `gcloud auth application-default login` (Terraform and libraries use these, not `gcloud auth login`)."),
    (r"AccessDenied|UnauthorizedOperation|is not authorized to perform|AuthorizationError|not authorized to access",
     "IAM refuses this identity. The message names the action and resource: run `cloud whoami` to see WHICH identity ran it, then add the permission (or use another role). "
     "Also look for an SCP, a permissions boundary or a resource policy (bucket/KMS key) denying it."),
    (r"PERMISSION_DENIED|does not have .*permission|Permission '.*' denied|\b403\b.*(forbidden|permission)|caller does not have permission",
     "GCP IAM refuses this account on this project/resource. Check the active account and project (`cloud whoami`), then the role: "
     "`gcloud projects get-iam-policy PROJECT --flatten=bindings --filter=bindings.members:ACCOUNT`."),
    (r"has not been used in project|SERVICE_DISABLED|accessNotConfigured|API .* is not enabled",
     "The API is not enabled on that project: `gcloud services enable NAME.googleapis.com --project PROJECT` (the name is in the error), wait a minute, retry."),
    (r"AADSTS70043|AADSTS700082|AADSTS50173|Interactive authentication is needed|Please run 'az login'|az login.*(expired|setup)|refresh token has expired|AADSTS\d+.*(expired|revoked)",
     "The Azure login expired or is missing: `az login` (add `--tenant TENANT` or `--use-device-code` on a server), then `az account show` to check the subscription."),
    (r"AuthorizationFailed|does not have authorization to perform action|AuthorizationPermissionMismatch|LinkedAuthorizationFailed",
     "Azure RBAC refuses this identity at that scope. The message names the action and the scope: run `cloud whoami` (which user/subscription ran it), then `az role assignment list --assignee ID --scope SCOPE`."),
    (r"SubscriptionNotFound|No subscription found|subscription .* (was )?not found|The subscription .* could not be found",
     "The CLI points at a subscription that is not visible to this login. `az account list -o table`, then `az account set --subscription ID`."),
    (r"MissingSubscriptionRegistration|NoRegisteredProviderFound|is not registered for (the )?(resource type|namespace)",
     "The resource provider is not registered in this subscription: `az provider register --namespace Microsoft.XXX` (name in the error), wait until `az provider show -n Microsoft.XXX --query registrationState` says Registered."),
    (r"RequestDisallowedByPolicy|disallowed by policy",
     "An Azure Policy blocks this request. The error names the policy assignment: read it (`az policy assignment show`), then change the request (region, SKU, tags) to comply, or ask the policy owner for an exemption."),
    (r"ResourceGroupNotFound|ResourceNotFound|ParentResourceNotFound|\(NotFound\)",
     "Azure cannot find it: wrong subscription or resource group (`cloud whoami`, `az group list -o table`), a typo, or it was deleted."),
    (r"InvalidTemplate|InvalidTemplateDeployment|DeploymentFailed|BicepCompileError|BCP\d{3}",
     "The ARM/Bicep deployment failed. The innermost error has the cause: `az deployment group show -g GROUP -n NAME --query properties.error`, and `az deployment operation group list` for the failing resource. Check first with `what-if`."),
    (r"SkuNotAvailable|QuotaExceeded.*(cores|vCPU)|OperationNotAllowed.*quota|AllocationFailed|ZonalAllocationFailed",
     "Azure has no capacity or quota for that SKU in that region/zone: pick another size/region (`az vm list-skus -l REGION`) or request a quota increase."),
    (r"StorageAccountAlreadyTaken|AccountNameInvalid|is already taken|NameAlreadyExists|DomainNameLabelNotAvailable",
     "That Azure name is global and taken (or invalid: storage accounts are 3-24 lowercase letters and digits). Pick another."),
    (r"QuotaExceeded|LimitExceeded|RequestLimitExceeded|Quota .*exceeded|rateLimitExceeded|ThrottlingException|Rate exceeded|TooManyRequests|\b429\b",
     "A quota or rate limit. If it is throttling, retry later or lower parallelism (`terraform apply -parallelism=5`); if it is a quota, request an increase or use another region."),
    (r"Error acquiring the state lock|state blob is already locked|ConditionalCheckFailedException.*lock",
     "Terraform's state is locked: another run is in progress or one crashed. Read the lock ID and who holds it in the message. Only when you are SURE nobody is running: `terraform force-unlock LOCK_ID`."),
    (r"Backend initialization required|Module not installed|Provider .* (is not|isn't) (installed|available)|Inconsistent dependency lock file|"
     r"Failed to query available provider packages|required plugins are not installed",
     "Terraform needs `terraform init` (add `-upgrade` after changing provider versions, `-reconfigure` after changing the backend)."),
    (r"already exists|EntityAlreadyExists|AlreadyExists|BucketAlreadyOwnedByYou|BucketAlreadyExists|Error 409|ResourceInUseException|AlreadyExistsException",
     "The thing already exists but Terraform does not know it: import it (`terraform import ADDRESS ID`, or an `import {}` block) or rename/remove the duplicate. For bucket names: they are global, pick another."),
    (r"Error: Cycle:", "Terraform found a dependency cycle between the resources listed: break it (remove a reference, use a separate resource for the rule/attachment)."),
    (r"Unsupported argument|Unsupported block type|Reference to undeclared|Invalid reference|Missing required argument|Unknown variable|Invalid function argument",
     "The configuration does not match the provider or module version. Check `terraform providers`, the version constraints, and the resource's docs for that version; for variables see `variables.tf` / tfvars."),
    (r"DependencyViolation|has dependent|is in use|cannot be deleted|ResourceInUse|resourceInUseByAnotherResource|still in use",
     "Something still uses it, so it cannot be deleted/changed yet (security group, subnet, bucket not empty, ENI...). Find and remove the dependents first, or fix the order."),
    (r"InvalidParameterValue|ValidationError|ValidationException|InvalidParameter|invalid value for|Invalid value for",
     "The cloud rejected a value. The part after the colon says which parameter and why (format, range, unsupported in this region/AZ/instance type)."),
    (r"NoSuchBucket|NotFound|ResourceNotFoundException|\b404\b|was not found|does not exist|NoSuchEntity",
     "It was not found: usually the wrong region/project/account (`cloud whoami`), a typo, or it was deleted outside Terraform (then `terraform plan` shows it to recreate, or `terraform state rm`)."),
    (r"context deadline exceeded|i/o timeout|dial tcp|Could not resolve host|Connect timeout|Unable to connect to the server|Temporary failure in name resolution",
     "Network trouble reaching the endpoint: VPN/proxy, DNS, wrong region endpoint, or a private cluster. Test with `curl -sI` against the endpoint shown."),
    (r"InvalidSubnet|InsufficientInstanceCapacity|ZONE_RESOURCE_POOL_EXHAUSTED|does not have enough resources",
     "No capacity for that instance type/zone right now. Try another zone or type, or retry later."),
]


def diagnose(text: str) -> List[str]:
    """Plain-words causes for the cloud errors found in `text` (each at most once, most specific first)."""
    out: List[str] = []
    for pattern, advice in RULES:
        if re.search(pattern, text, re.I) and advice not in out:
            out.append(advice)
    m = re.search(r"Plan:\s+(\d+) to add,\s+(\d+) to change,\s+(\d+) to destroy", text)
    if m and int(m.group(3)):
        out.append(f"This plan DESTROYS {m.group(3)} resource(s) (adds {m.group(1)}, changes {m.group(2)}). Read which ones (lines with `destroy` / `must be replaced`) before any apply.")
    return out[:4]


def diagnosis_block(text: str) -> str:
    notes = diagnose(text)
    return ("\n\n[diagnosis]\n" + "\n".join(f"- {n}" for n in notes)) if notes else ""


CLOUD_PROGS = ("aws", "gcloud", "gsutil", "bq", "terraform", "tofu", "kubectl", "az", "helm", "pulumi", "terragrunt")


def add_diagnosis(command: str, out: str) -> str:
    """For run_shell: when a cloud command failed, say what the error usually means."""
    if not re.search(r"(^|[;&|]\s*|\s)(" + "|".join(CLOUD_PROGS) + r")\b", command) or not re.match(r"\s*\[exit [1-9]", out):
        return out
    return out + diagnosis_block(out)
