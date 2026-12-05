#!/bin/sh
# SPDX-FileCopyrightText: 2026 PCSX2 agent-debug fork contributors
# SPDX-License-Identifier: MIT
#
# Disable upstream PCSX2's own GitHub Actions workflows on a fork, through the
# GitHub API (the workflow files stay as upstream wrote them, so merges of
# upstream do not conflict). Kept enabled: this fork's workflows (agent-*.yml)
# and upstream's reusable build workflows, which only run when called.
#
#   agent/scripts/disable_upstream_workflows.sh OWNER/REPO            # list what would change
#   agent/scripts/disable_upstream_workflows.sh OWNER/REPO --apply    # disable them
#
# Needs the GitHub CLI (`gh`), logged in with the `workflow` scope. Run it again
# after every push of a branch that brings new upstream workflow files: GitHub
# only lists a workflow once it has seen it run or be scheduled.
set -eu

repo="${1:-}"
apply="${2:-}"
case "$repo" in
  */*) ;;
  *) echo "usage: $0 OWNER/REPO [--apply]" >&2; exit 2 ;;
esac
if [ "$(printf '%s' "$repo" | tr 'A-Z' 'a-z')" = "pcsx2/pcsx2" ]; then
  echo "refusing: that is upstream's repository" >&2
  exit 2
fi

# called by agent-build.yml (workflow_call only: they never start by themselves)
keep='linux_build_qt.yml windows_build_qt.yml windows_deps_build.yml macos_build.yml linux_build_flatpak.yml'

gh api "repos/$repo/actions/workflows" --paginate \
  -q '.workflows[] | [.id, .state, .path] | @tsv' |
while IFS="$(printf '\t')" read -r id state path; do
  name="${path##*/}"
  case "$name" in agent-*.yml) echo "keep      $path ($state): this fork's"; continue ;; esac
  case " $keep " in *" $name "*) echo "keep      $path ($state): reusable, called by agent-build.yml"; continue ;; esac
  case "$path" in .github/workflows/*) ;; *) echo "skip      $path ($state): not a workflow file"; continue ;; esac
  if [ "$state" != "active" ]; then
    echo "already   $path ($state)"
  elif [ "$apply" = "--apply" ]; then
    gh api -X PUT "repos/$repo/actions/workflows/$id/disable" >/dev/null
    echo "disabled  $path"
  else
    echo "would disable  $path"
  fi
done
