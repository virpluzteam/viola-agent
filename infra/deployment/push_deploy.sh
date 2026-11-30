#!/usr/bin/env bash
set -euo pipefail

check_only=false
if [[ $# -eq 1 && "$1" == --check ]]; then
  check_only=true
elif [[ $# -lt 1 || $# -gt 2 || ( $# -eq 2 && "$2" != --yes ) ]]; then
  printf 'Usage: bash %s "commit message" [--yes]\n       bash %s --check\n' "$0" "$0" >&2
  exit 1
fi
message=$1
[[ -n "$message" ]] || { printf '%s\n' 'Commit message must not be empty.' >&2; exit 1; }

cd "$(dirname "$0")/../.."
repo_root=$(git rev-parse --show-toplevel)
cd "$repo_root"
branch=$(git symbolic-ref --quiet --short HEAD) || {
  printf '%s\n' 'Cannot deploy from a detached HEAD.' >&2
  exit 1
}
git remote get-url origin >/dev/null
command -v gcloud >/dev/null

project=${GCP_PROJECT:-eco-green-group}
zone=${GCP_ZONE:-asia-east2-c}
target=${GCP_SSH_TARGET:-virpluz@dev-egg}
remote_dir=${VM_REPO_DIR:-/home/virpluz/egg}
ssh_args=(--project="$project" --zone="$zone" "$target" --quiet)

remote_run() {
  local remote_command
  printf -v remote_command 'bash -s -- %q %q %q %q' "$remote_dir" "$branch" "$1" "${2:-}"
  gcloud compute ssh "${ssh_args[@]}" --command="$remote_command" <<'REMOTE'
set -euo pipefail
export GIT_TERMINAL_PROMPT=0
export GIT_SSH_COMMAND='ssh -o BatchMode=yes'
repo_dir=$1
branch=$2
mode=$3
expected_commit=$4
cd "$repo_dir"
[[ "$(git rev-parse --show-toplevel)" == "$(pwd -P)" ]] || {
  printf '%s\n' 'VM_REPO_DIR must be the repository root.' >&2
  exit 1
}
[[ -z "$(git ls-files -- infra/config infra/certs infra/deployment/.env)" ]] || {
  printf '%s\n' 'VM secrets or certificates are tracked by Git; remove them from tracking before deploying.' >&2
  exit 1
}
[[ -z "$(git status --porcelain -- . ':(exclude)infra/config' ':(exclude)infra/certs' ':(exclude)infra/deployment/.env')" ]] || {
  printf '%s\n' 'VM repository has local changes; refusing to overwrite them.' >&2
  exit 1
}
[[ "$(git symbolic-ref --quiet --short HEAD)" == "$branch" ]] || {
  printf 'VM must already be on branch %s. Switch it explicitly before deploying.\n' "$branch" >&2
  exit 1
}
[[ -f infra/deployment/.env ]] || {
  printf '%s\n' 'Configure infra/deployment/.env on the VM before deploying.' >&2
  exit 1
}
docker info >/dev/null
docker compose version
if [[ "$mode" == check ]]; then
  git ls-remote --exit-code origin "refs/heads/$branch" >/dev/null
  printf '%s\n' 'VM preflight passed: checkout, environment file, Docker, Compose, and Git read access.'
  exit 0
fi
git pull --ff-only origin "$branch"
[[ "$(git rev-parse HEAD)" == "$expected_commit" ]] || {
  printf '%s\n' 'VM revision differs from the pushed commit; deployment aborted.' >&2
  exit 1
}
chmod 600 infra/deployment/.env
bash infra/deployment/deploy_full.sh
REMOTE
}

[[ -z "$(git ls-files -- infra/config infra/certs infra/deployment/.env)" ]] || {
  printf '%s\n' 'Local secrets or certificates are tracked/staged; remove them from tracking before deploying.' >&2
  exit 1
}
for protected_path in infra/config/.deployment-check infra/certs/.deployment-check infra/deployment/.env; do
  git check-ignore -q "$protected_path" || {
    printf 'Required Git ignore rule missing for %s; deployment aborted.\n' "$protected_path" >&2
    exit 1
  }
done
printf 'Target: %s, project: %s, zone: %s, branch: %s, checkout: %s\n' "$target" "$project" "$zone" "$branch" "$remote_dir"
remote_run check
if [[ "$check_only" == true ]]; then
  printf '%s\n' 'Check complete. No files committed, pushed, pulled, or deployed. Application configuration and health are checked during deployment.'
  exit 0
fi

git status --short
if [[ "${2:-}" != --yes ]]; then
  printf 'Stage ALL non-ignored changes, commit, push %s, and deploy to %s? [y/N] ' "$branch" "$target"
  read -r answer
  [[ "$answer" == y || "$answer" == Y ]] || exit 1
fi

git add -A
if ! git diff --cached --quiet; then
  git commit -m "$message"
fi
commit=$(git rev-parse HEAD)
git push origin "HEAD:refs/heads/$branch"
printf 'Deploying commit %s to %s\n' "$commit" "$target"
if ! remote_run deploy "$commit"; then
  printf '%s\n' 'Remote deployment failed. The commit remains pushed; no rollback was performed. Inspect Compose status and logs on the VM before retrying.' >&2
  exit 1
fi
printf 'Deployment complete: %s at %s\n' "$target" "$commit"