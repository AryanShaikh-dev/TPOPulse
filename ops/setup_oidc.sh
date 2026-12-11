#!/usr/bin/env bash
set -euo pipefail

DRY_RUN=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    *)
      echo "Unknown argument: $arg" >&2
      exit 2
      ;;
  esac
done

: "${SUBSCRIPTION_ID:?Set SUBSCRIPTION_ID}"
: "${RESOURCE_GROUP:?Set RESOURCE_GROUP}"
: "${VM_NAME:?Set VM_NAME}"
: "${GITHUB_OWNER:?Set GITHUB_OWNER}"
: "${GITHUB_REPO:?Set GITHUB_REPO}"
GITHUB_BRANCH="${GITHUB_BRANCH:-main}"
APP_NAME="${APP_NAME:-tpo-pulse-vm-starter}"
ROLE_NAME="${ROLE_NAME:-TPO-Pulse VM Starter}"

VM_SCOPE="/subscriptions/${SUBSCRIPTION_ID}/resourceGroups/${RESOURCE_GROUP}/providers/Microsoft.Compute/virtualMachines/${VM_NAME}"

run_cmd() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[DRY-RUN] $*"
  else
    "$@"
  fi
}

echo "Creating custom role '${ROLE_NAME}' scoped to ${VM_SCOPE}..."
TMP_ROLE_JSON="$(mktemp)"
trap 'rm -f "$TMP_ROLE_JSON"' EXIT
cat > "$TMP_ROLE_JSON" <<EOF
{
  "Name": "${ROLE_NAME}",
  "IsCustom": true,
  "Description": "Least-privilege role to read, start, and deallocate a single Azure VM.",
  "Actions": [
    "Microsoft.Compute/virtualMachines/read",
    "Microsoft.Compute/virtualMachines/start/action",
    "Microsoft.Compute/virtualMachines/deallocate/action"
  ],
  "NotActions": [],
  "DataActions": [],
  "NotDataActions": [],
  "AssignableScopes": [
    "${VM_SCOPE}"
  ]
}
EOF

run_cmd az role definition create --role-definition "$TMP_ROLE_JSON" || \
  run_cmd az role definition update --role-definition "$TMP_ROLE_JSON"

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[DRY-RUN] az ad app create --display-name ${APP_NAME}"
  echo "[DRY-RUN] az ad sp create --id <APP_ID>"
  echo "[DRY-RUN] az ad app federated-credential create --id <APP_ID> --parameters ..."
  echo "[DRY-RUN] az role assignment create --assignee <APP_ID> --role '${ROLE_NAME}' --scope '${VM_SCOPE}'"
  exit 0
fi

APP_ID="$(az ad app list --display-name "$APP_NAME" --query '[0].appId' -o tsv)"
if [[ -z "$APP_ID" ]]; then
  APP_ID="$(az ad app create --display-name "$APP_NAME" --query appId -o tsv)"
fi
az ad sp create --id "$APP_ID" >/dev/null 2>&1 || true

az ad app federated-credential create --id "$APP_ID" --parameters "{
  \"name\": \"github-${GITHUB_BRANCH}\",
  \"issuer\": \"https://token.actions.githubusercontent.com\",
  \"subject\": \"repo:${GITHUB_OWNER}/${GITHUB_REPO}:ref:refs/heads/${GITHUB_BRANCH}\",
  \"description\": \"GitHub Actions OIDC for ${GITHUB_OWNER}/${GITHUB_REPO}\",
  \"audiences\": [\"api://AzureADTokenExchange\"]
}" >/dev/null 2>&1 || true

az role assignment create \
  --assignee "$APP_ID" \
  --role "$ROLE_NAME" \
  --scope "$VM_SCOPE" >/dev/null

TENANT_ID="$(az account show --query tenantId -o tsv)"
echo "Done. Set these GitHub repository variables (Settings -> Secrets and variables -> Actions -> Variables):"
echo "  AZURE_CLIENT_ID=${APP_ID}"
echo "  AZURE_TENANT_ID=${TENANT_ID}"
echo "  AZURE_SUBSCRIPTION_ID=${SUBSCRIPTION_ID}"
echo "  AZURE_RESOURCE_GROUP=${RESOURCE_GROUP}"
echo "  AZURE_VM_NAME=${VM_NAME}"

