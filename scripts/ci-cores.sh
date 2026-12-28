#!/usr/bin/env bash
# Core dumps for CI runs, so that a gatewayd that dies from a signal explains itself.
#
#   ci-cores.sh enable DIR       point the kernel's core_pattern at DIR and prove the chain works
#   ci-cores.sh report DIR EXE   print a native backtrace of every thread of every core in DIR and
#                                collect the binaries and libraries the cores need, next to them
#
# `enable` needs sudo and must run on the runner before the tests. The tests must run in a shell
# that has raised the limit (`ulimit -c unlimited`), because the limit is per process tree and a
# step cannot change the limit of the next one. `report` installs gdb only when there is a core, so a
# green run pays nothing for it.
#
# The self-test of `enable` never fails the job: a runner that cannot dump cores gets a warning.
# gatewayd in standalone mode is dumpable. Managed mode clears the dumpable flag (harden.rs) on
# purpose, so a crash there leaves no core.
set -uo pipefail

enable() {
  local dir=$1
  mkdir -p "$dir"
  if ! sudo sysctl -w kernel.core_pattern="$dir/core.%e.%p.%t" >/dev/null; then
    echo "::warning::cannot set kernel.core_pattern; a crash will leave no core"
    return 0
  fi
  # A throwaway process that dies from SIGSEGV must leave a core file in DIR.
  (
    ulimit -c unlimited
    sh -c 'kill -SEGV $$'
  ) >/dev/null 2>&1
  local found=("$dir"/core.sh.*)
  if [ -e "${found[0]}" ]; then
    rm -f "${found[@]}"
    echo "core dumps are on: $(cat /proc/sys/kernel/core_pattern)"
  else
    echo "::warning::a process killed by SIGSEGV left no core in $dir; a crash will leave no core"
  fi
}

report() {
  local dir=$1 exe=${2:-}
  shopt -s nullglob
  local cores=("$dir"/core.*)
  if [ "${#cores[@]}" -eq 0 ]; then
    echo "no core dumps in $dir"
    return 0
  fi
  echo "${#cores[@]} core dump(s) in $dir"
  # Keep the artifact small when a whole group of tests crashes: the first ten.
  local kept=("${cores[@]:0:10}")
  local extra=("${cores[@]:10}")
  [ "${#extra[@]}" -gt 0 ] && rm -f "${extra[@]}"

  if ! command -v gdb >/dev/null; then
    sudo apt-get update -qq
    sudo apt-get install --no-install-recommends -y gdb libc6-dbg >/dev/null
  fi

  mkdir -p "$dir/binaries"
  local out="$dir/backtraces.txt"
  : >"$out"
  local core name target
  for core in "${kept[@]}"; do
    name=$(basename "$core")
    target=""
    # core.<command>.<pid>.<time>: only gatewayd's own cores are matched with the binary built here.
    case "$name" in core.gatewayd.*) target=$exe ;; esac
    # The core records the path it was started from; prefer it, so that a run with more than one
    # gatewayd binary matches each core with its own.
    started_from=$(file -b "$core" 2>/dev/null | sed -n "s/.*execfn: '\([^']*\)'.*/\1/p")
    if [ -n "$started_from" ] && [ -f "$started_from" ]; then
      target=$started_from
    fi
    {
      echo "================ $name ================"
      gdb -batch -nx \
        -ex 'set pagination off' \
        -ex 'set print thread-events off' \
        -ex 'info program' \
        -ex 'print $_siginfo' \
        -ex 'info threads' \
        -ex 'thread apply all bt full' \
        -ex 'x/16i $pc-24' \
        -ex 'info registers' \
        -ex 'info sharedlibrary' \
        -ex 'info proc mappings' \
        ${target:+"$target"} -c "$core" 2>&1
    } | tee -a "$out"
    # The libraries of the crashed binary, copied as they are on this machine, so the core can be
    # read on another one.
    if [ -n "$target" ] && [ -f "$target" ]; then
      # Binaries of the same name from different folders: keep the folder in the copy's name.
      cp -n "$target" "$dir/binaries/$(echo "$target" | tr '/' '_')" 2>/dev/null
      ldd "$target" 2>/dev/null | awk '$3 ~ /^\// {print $3}' | while read -r lib; do
        cp -nL "$lib" "$dir/binaries/" 2>/dev/null
      done
    fi
  done
  echo "backtraces are in $out"
}

case "${1:-}" in
  enable) enable "${2:?directory}" ;;
  report) report "${2:?directory}" "${3:-}" ;;
  *)
    echo "usage: $0 enable DIR | report DIR EXE" >&2
    exit 2
    ;;
esac
