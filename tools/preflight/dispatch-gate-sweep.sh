#!/usr/bin/env bash
# Dispatch an API gate sweep for a branch - UNLESS THAT SHA ALREADY HAS A CERTIFICATE OR A LIVE CLAIM.
#
# WHY THIS EXISTS. gate-image.yml's concurrency group is `api-gate` with cancel-in-progress: false, so
# exactly one run holds the group and a newly queued run CANCELS the pending one. On 2 Jan 2027 a
# dispatch for a sha that was already certified (db40af27, certified at 17:51:11Z by a pull_request run)
# held the only slot for forty minutes and cancelled, with zero jobs created: main's own push run
# (53335133919), #93's pull_request run (53335086469) and the dispatch that was meant to replace it
# (53335585372). A redundant dispatch does not waste forty minutes - it kills the runs that matter,
# including main's.
#
# SO THE CHECK COMES BEFORE THE DISPATCH, in the same script, because a rule kept by remembering is a
# rule that gets forgotten. A certificate or a live claim means nothing is owed.
#
# USAGE: tools/preflight/dispatch-gate-sweep.sh <branch> [--force]
# EXIT:  0 dispatched, or nothing owed (says which); 1 the request could not be answered; 2 usage.
set -uo pipefail

BRANCH="${1:-}"
FORCE="${2:-}"
if [ -z "$BRANCH" ]; then
  echo "usage: tools/preflight/dispatch-gate-sweep.sh <branch> [--force]" >&2
  exit 2
fi

TOKEN="${GITHUB_TOKEN:-}"
if [ -z "$TOKEN" ] && [ -r "$HOME/.git-credentials" ]; then
  TOKEN=$(sed -E 's#https://[^:]*:([^@]*)@github.com.*#\1#' "$HOME/.git-credentials" | head -1)
fi
if [ -z "$TOKEN" ] && [ -r /workspace/.git-credentials ]; then
  TOKEN=$(sed -E 's#https://[^:]*:([^@]*)@github.com.*#\1#' /workspace/.git-credentials | head -1)
fi
if [ -z "$TOKEN" ]; then
  echo "dispatch-gate-sweep: no token (set GITHUB_TOKEN or a github.com line in ~/.git-credentials)" >&2
  exit 1
fi

API="${GATE_API:-https://api.github.com/repos/zizoahmed50615-afk/pharmaos}"

SHA=$(curl -fsS -H "Authorization: token $TOKEN" "$API/git/ref/heads/$BRANCH" 2>/dev/null | sed -n 's/.*"sha": *"\([0-9a-f]\{40\}\)".*/\1/p' | head -1)
if [ -z "$SHA" ]; then
  echo "dispatch-gate-sweep: cannot read the head of $BRANCH - not dispatching" >&2
  exit 1
fi

# ASK FOR THE EXACT PATH, NOT FOR THE WHOLE TREE. The first version of this script listed
# `git/trees/api-gate-record?recursive=1` and grepped it - and it dispatched for a sha that was already
# certified, because the tree listing is truncated once the ref grows and the path was simply not in the
# answer. A listing that can be short is not a record that is empty, so the check is a single contents
# request whose 404 means absent and whose anything-else means present.
#
# 200 = the certificate is there (nothing owed). 404 = it is not (dispatch). ANY OTHER CODE = the
# question could not be answered, and an unread record is not a clear one.
cert_state() { # cert_state <path>
  local code
  code=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: token $TOKEN" \
    "$API/contents/$1?ref=api-gate-record")
  case "$code" in
    200) echo present ;;
    404) echo absent ;;
    *)   echo "error:$code" ;;
  esac
}

CERT=$(cert_state "gate-verdicts/${SHA}.green.txt")
case "$CERT" in
  present)
    echo "NOTHING OWED: $BRANCH is $SHA and the gate already certified it (gate-verdicts/${SHA}.green.txt)."
    echo "  A dispatch here would hold the only gate slot and cancel the runs that matter."
    exit 0 ;;
  absent) : ;;
  *)
    echo "dispatch-gate-sweep: cannot answer whether $SHA is certified ($CERT) - not dispatching" >&2
    exit 1 ;;
esac

CLAIM=$(cert_state "gate-claims/${SHA}.claim.txt")
case "$CLAIM" in
  present)
    if [ "$FORCE" != "--force" ]; then
      echo "NOTHING OWED YET: $BRANCH is $SHA and a claim says a sweep is already producing its"
      echo "  certificate (gate-claims/${SHA}.claim.txt). A claim that outlives its ceiling goes red"
      echo "  on its own, so waiting is the correct action."
      exit 0
    fi ;;
  absent) : ;;
  *)
    echo "dispatch-gate-sweep: cannot answer whether a claim exists ($CLAIM) - not dispatching" >&2
    exit 1 ;;
esac

if [ "$FORCE" = "--force" ]; then
  echo "FORCED: dispatching for $SHA despite the check above - say why in the PR."
fi

CODE=$(curl -s -o /dev/null -w '%{http_code}' -X POST \
  -H "Authorization: token $TOKEN" -H "Accept: application/vnd.github+json" \
  "$API/actions/workflows/gate-image.yml/dispatches" \
  -d "{\"ref\":\"$BRANCH\",\"inputs\":{\"workers\":\"1\"}}")
if [ "$CODE" != "204" ]; then
  echo "dispatch-gate-sweep: GitHub answered $CODE for the dispatch of $SHA on $BRANCH" >&2
  exit 1
fi
echo "DISPATCHED: gate sweep for $BRANCH ($SHA). One at a time - wait for it to conclude."
