#!/usr/bin/env bash
# Offline checks only. No kubeadm, kubectl or network access.
set -euo pipefail
cd "$(dirname "$0")/.."
source k8s/config.env
source k8s/lib.sh
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
export POLAR_FILE="$tmp/polar"
printf '%s\n' master=true nodes=3 lightstar.io/cluster-environment=k8s-1 >"$POLAR_FILE"
identify_member k8s-1-worker-1
[[ $ROLE == master && $ENV_NAME == k8s-1 && $EXPECTED_NODES == 3 ]]
source k8s-ovn/config.env
printf '%s\n' worker=true master=false nodes=3 lightstar.io/cluster-environment=k8s-1 \
  'note=$(touch "$tmp/unexpected")' >"$POLAR_FILE"
for host in k8s-1-master gpu-a cpu-b; do
  identify_member "$host"
  [[ $ROLE == worker && $ENV_NAME == k8s-1 && $EXPECTED_NODES == 3 && ! -e $tmp/unexpected ]]
  render_template k8s/kubeadm-join.yaml.tmpl "$tmp/join.yaml" \
    MASTER_IP=10.78.0.2 JOIN_TOKEN=unused CA_CERT_HASH=unused \
    "WORKER_HOSTNAME=$host" WORKER_IP=10.78.0.3
  grep -Fqx "  name: \"$host\"" "$tmp/join.yaml"
done
for bad in 'nodes=3' 'master=true' 'worker=true nodes=1' 'worker=true nodes=17' \
    'worker=true nodes=x' 'worker=true master=true nodes=2' 'worker=true worker=true nodes=3' \
    'worker=true nodes=3 nodes=2' 'worker=true nodes=3 lightstar.io/cluster-environment=../x'; do
  printf '%s\n' $bad >"$POLAR_FILE"
  if (identify_member k8s-1-master) 2>/dev/null; then exit 1; fi
done
rm "$POLAR_FILE"
if (identify_member k8s-1-master) 2>/dev/null; then exit 1; fi

ready() {
  python3 - "$@" >"$tmp/nodes.json" <<'PY'
import json, sys
items = []
for arg in sys.argv[1:]:
    name, _, state = arg.partition(":")
    condition = {"type": "Ready", "status": state or "True"}
    items.append({"metadata": {"name": name}, "status": {"conditions": [condition]}})
print(json.dumps({"items": items}))
PY
  python3 k8s/k8s_env.py nodes-ready --file "$tmp/nodes.json" --expected control --min 3 >"$tmp/result"
}
ready gpu-a control cpu-b
grep -q 'ready=3 total=3 expected=3' "$tmp/result"
if ready control gpu-a; then exit 1; fi
if ready control gpu-a cpu-b:False; then exit 1; fi
if ready gpu-a gpu-b cpu-b; then exit 1; fi
echo 'PASS /etc/polar roles, node count, join config and readiness'
