#!/bin/sh
# easybutt0n-493: runs the four cgroup test files inside a delegated cgroup.
#
# Started by the PR Gate as a transient systemd unit with Delegate= and
# DelegateSubgroup=: systemd then puts this process into a SUBGROUP of the
# unit's cgroup and leaves the unit's cgroup itself without a process, so its
# controllers can be enabled.  The cgroup cases take the PARENT of their own
# cgroup as the base, and that parent is the unit's delegated cgroup.
#
# A file of its own, not text inside the workflow: the inline version was cut
# in two by an apostrophe in one of its comments.
set -eu
own=$(sed -n 's/^0:://p' /proc/self/cgroup)
base=$(dirname "/sys/fs/cgroup$own")
echo "cgroup delegated run: pytest sits in $own, the base is $base"
echo "cgroup delegated run: processes in the base: $(wc -l < "$base/cgroup.procs")"
echo "+memory +pids" > "$base/cgroup.subtree_control"
echo "cgroup delegated run: controllers of the base: $(cat "$base/cgroup.subtree_control")"
python -m pytest -p no:cacheprovider -q --collect-only "$@" > .pr-gate/cgroup-collect.txt 2>&1
exec python -m pytest -p no:cacheprovider -q -rfsx --junitxml=.pr-gate/cgroup-junit.xml "$@"
