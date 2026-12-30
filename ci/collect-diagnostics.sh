#!/usr/bin/env bash
set -euo pipefail

: "${KUBECONFIG:?KUBECONFIG must point to the tunneled Intel SNO kubeconfig}"
NAMESPACE="${GPU_TEST_NAMESPACE:-gpu-validation}"
ARTIFACT_DIR="${ARTIFACT_DIR:-test-results}"
RUN_MUST_GATHER=false
while [[ $# -gt 0 ]]; do
    case "$1" in
        --namespace)
            [[ $# -ge 2 ]] || { echo "--namespace requires a value" >&2; exit 2; }
            NAMESPACE="$2"
            shift 2
            ;;
        --must-gather)
            RUN_MUST_GATHER=true
            shift
            ;;
        *)
            echo "Unknown argument: $1" >&2
            exit 2
            ;;
    esac
done
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUTPUT_DIR="${ARTIFACT_DIR}/intel-ci-diagnostics-${STAMP}"
mkdir -p "${OUTPUT_DIR}"
chmod 700 "${OUTPUT_DIR}"

capture() {
    local name="$1"
    shift
    "$@" >"${OUTPUT_DIR}/${name}.txt" 2>&1 || true
}

capture cluster-version oc get clusterversion version -o yaml
capture cluster-operators oc get clusteroperators
capture nodes oc get nodes -o wide
capture gpu-policy oc get clusterpolicy gpu-dra -o yaml
capture device-classes oc get deviceclasses.resource.k8s.io -o yaml
capture resource-slices oc get resourceslices.resource.k8s.io -o yaml
capture operator-pods oc get pods -n intel-gpu-base-operator -o wide
capture operator-events oc get events -n intel-gpu-base-operator --sort-by=.lastTimestamp
capture test-pods oc get pods -n "${NAMESPACE}" -o wide
capture test-events oc get events -n "${NAMESPACE}" --sort-by=.lastTimestamp

for pod in gpu-reachability gpu-smoke gpu-no-claim-control; do
    if oc get pod "${pod}" -n "${NAMESPACE}" >/dev/null 2>&1; then
        capture "${pod}-describe" oc describe pod "${pod}" -n "${NAMESPACE}"
        capture "${pod}-logs" oc logs "${pod}" -n "${NAMESPACE}" --all-containers=true
    fi
done

if [[ "${RUN_MUST_GATHER}" == true ]]; then
    oc adm must-gather --dest-dir="${OUTPUT_DIR}/must-gather" \
        >"${OUTPUT_DIR}/must-gather.log" 2>&1 || true
fi

echo "Diagnostics saved to ${OUTPUT_DIR}"
