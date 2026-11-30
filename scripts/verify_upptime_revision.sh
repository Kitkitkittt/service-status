#!/usr/bin/env bash
# verify_upptime_revision.sh -- qg4 private scratch revision gate.
#
# Queued-run model (from qg2): the attached checkout is the LATEST master tip
# (HEAD == refs/remotes/origin/master), while GITHUB_SHA may name an OLDER
# commit. The event object is resolved/fetched by exact SHA only.
#
# qg4 correction: the single executing workflow YAML path and the canonical
# GITHUB_WORKFLOW_REF expectation are derived from one already-allowlisted
# literal filename argument. No path is parsed from an event payload.

set -euo pipefail

readonly CANON_REPO='Kitkitkittt/service-status'
readonly CANON_BRANCH_REF='refs/heads/master'
readonly CANON_MASTER_REF='refs/remotes/origin/master'
readonly REVISION_MARKER='UPPTIME_REVISION_GATE_OK'

ALLOWED_WORKFLOWS=(uptime.yml response-time.yml summary.yml graphs.yml)

die() { printf 'verify_upptime_revision: %s\n' "$*" >&2; exit 2; }

# --- args: validate the literal filename FIRST -------------------------------
[[ $# -eq 2 ]] || die "usage: $0 EVENT_SHA WORKFLOW_FILENAME"
event_sha=$1
workflow_arg=$2

valid=0
for allowed in "${ALLOWED_WORKFLOWS[@]}"; do
  if [[ "$workflow_arg" == "$allowed" ]]; then valid=1; break; fi
done
[[ $valid -eq 1 ]] || die "workflow filename not allowed: '$workflow_arg'"

# Derive BOTH identities from that same validated argument. This is the single
# bound executing YAML path; no other workflow YAML is in BOUND_PATHS.
workflow_yaml=".github/workflows/${workflow_arg}"
expected_wf_ref="${CANON_REPO}/${workflow_yaml}@${CANON_BRANCH_REF}"

[[ "$event_sha" =~ ^[a-f0-9]{40}$ ]] || die "event SHA is not 40 lowercase hex: '$event_sha'"

# --- canonical context -------------------------------------------------------
: "${GITHUB_REPOSITORY:?GITHUB_REPOSITORY required}"
[[ "$GITHUB_REPOSITORY" == "$CANON_REPO" ]] || die "wrong repository: $GITHUB_REPOSITORY"
: "${GITHUB_REF:?GITHUB_REF required}"
[[ "$GITHUB_REF" == "$CANON_BRANCH_REF" ]] || die "wrong ref: $GITHUB_REF"
: "${GITHUB_EVENT_NAME:?GITHUB_EVENT_NAME required}"
case "$GITHUB_EVENT_NAME" in
  schedule|repository_dispatch|workflow_dispatch) ;;
  *) die "unsupported event: $GITHUB_EVENT_NAME" ;;
esac
: "${GITHUB_WORKFLOW_REF:?GITHUB_WORKFLOW_REF required}"
[[ "$GITHUB_WORKFLOW_REF" == "$expected_wf_ref" ]] || \
  die "wrong workflow ref: got '$GITHUB_WORKFLOW_REF', expected '$expected_wf_ref' (derived from '$workflow_arg')"
: "${GITHUB_WORKFLOW_SHA:?GITHUB_WORKFLOW_SHA required}"
[[ "$GITHUB_WORKFLOW_SHA" == "$event_sha" ]] || die 'GITHUB_WORKFLOW_SHA != event SHA'

git rev-parse --is-inside-work-tree >/dev/null 2>&1 || die 'not in a git worktree'

# --- attachment: latest master, independent of event SHA ---------------------
symbolic_ref=$(git symbolic-ref --quiet HEAD 2>/dev/null || true)
[[ "$symbolic_ref" == "$CANON_BRANCH_REF" ]] || die "HEAD symbolic ref is not master: '$symbolic_ref'"
upstream=$(git rev-parse --abbrev-ref --symbolic-full-name '@{upstream}' 2>/dev/null || true)
[[ "$upstream" == 'origin/master' ]] || die "HEAD upstream is not origin/master: '$upstream'"
head_sha=$(git rev-parse --verify HEAD)
remote_ref=$(git rev-parse --verify "$CANON_MASTER_REF")
[[ "$head_sha" == "$remote_ref" ]] || die 'HEAD != checked-out refs/remotes/origin/master (latest attached tip)'

# --- event object: exact SHA only; may be older than HEAD --------------------
git cat-file -e "${event_sha}^{commit}" 2>/dev/null || \
  die "event commit object missing: $event_sha (bootstrap must fetch by exact SHA)"
event_commit=$(git rev-parse --verify "${event_sha}^{commit}")
[[ "$event_commit" == "$event_sha" ]] || die 'event SHA did not resolve to itself'

# --- common bound facts + the ONE derived workflow YAML ----------------------
BOUND_PATHS=(
  '.upptimerc.yml'
  '.github/actions/upptime-v1'
  '.github/actions/upptime-v1.manifest.json'
  'scripts/verify_upptime_revision.sh'
  'scripts/verify_action_package.py'
  'scripts/upptime-shared-facts.txt'
  "$workflow_yaml"
)

declare -A evt_mode evt_type evt_oid
for path in "${BOUND_PATHS[@]}"; do
  evt_full=$(git ls-tree -r -t "$event_sha" -- "$path") || die "ls-tree event failed: $path"
  chk_full=$(git ls-tree -r -t "$head_sha" -- "$path") || die "ls-tree HEAD failed: $path"
  [[ -n "$evt_full" ]] || die "event commit missing bound path: $path"
  [[ -n "$chk_full" ]] || die "HEAD missing bound path: $path"
  # Compare ONLY the record whose name is exactly this bound path. git ls-tree
  # also emits ancestor trees (e.g. .github) whose OIDs legitimately differ
  # when a sibling workflow changes; they are not this bound path.
  evt=$(printf '%s\n' "$evt_full" | awk -F '\t' -v p="$path" '$2 == p {print}')
  chk=$(printf '%s\n' "$chk_full" | awk -F '\t' -v p="$path" '$2 == p {print}')
  [[ -n "$evt" ]] || die "event commit missing bound path entry: $path"
  [[ -n "$chk" ]] || die "HEAD missing bound path entry: $path"
  [[ "$evt" == "$chk" ]] || die "bound path changed between event and HEAD: $path"
  while IFS=$'\t' read -r meta name; do
    [[ -n "$meta" ]] || continue
    read -r mode typ oid <<< "$meta"
    evt_mode["$name"]=$mode
    evt_type["$name"]=$typ
    evt_oid["$name"]=$oid
  done <<< "$evt_full"
done

# --- index and worktree cleanliness for bound paths --------------------------
idx=$(git ls-files -s -z -- "${BOUND_PATHS[@]}" | tr '\0' '\n' | sed -E 's/^([0-7]+) ([0-9a-f]+) [0-9]+\t/\1 blob \2\t/')
evt_idx=$(git ls-tree -r "$event_sha" -- "${BOUND_PATHS[@]}")
[[ "$idx" == "$evt_idx" ]] || die 'index differs from event tree for bound paths'

while IFS= read -r -d '' name; do
  [[ -n "${evt_oid[$name]+x}" ]] || die "unexpected tracked bound file: $name"
  [[ "${evt_type[$name]}" == 'blob' ]] || continue
  [[ -f "$name" && ! -L "$name" ]] || die "bound path wrong kind (symlink/non-file): $name"
  [[ "$(git hash-object -- "$name")" == "${evt_oid[$name]}" ]] || die "bound path content changed in worktree: $name"
  mode=$(stat -c '%a' -- "$name")
  if [[ "${evt_mode[$name]}" == 100755 ]]; then
    [[ $(( 8#$mode & 0111 )) -ne 0 ]] || die "bound path lost executable bit: $name"
  else
    [[ $(( 8#$mode & 0111 )) -eq 0 ]] || die "bound path gained executable bit: $name"
  fi
done < <(git ls-files -z -c -- "${BOUND_PATHS[@]}")

# --exclude='*' lists every untracked file regardless of .gitignore/exclude.
while IFS= read -r -d '' name; do
  die "untracked/ignored bound file present: $name"
done < <(git ls-files -z -o -i --exclude='*' -- "${BOUND_PATHS[@]}")

for path in "${BOUND_PATHS[@]}"; do
  [[ -e "$path" || -L "$path" ]] || die "bound path missing from worktree: $path"
done

printf '%s\n' "$REVISION_MARKER"
