#!/usr/bin/env bash
set -euo pipefail

: "${KUBECONFIG:?KUBECONFIG must point to the tunneled Intel SNO kubeconfig}"

NAMESPACE="${GPU_TEST_NAMESPACE:-gpu-validation}"
IMAGE="quay.io/abyrne_openshift/ubuntu-neo-test@sha256:1cec2ced159c8a3081fb4c9e70aacc7e7f5b9828662f226e57eba6d57f2b095f"
EXPECTED_BDF="${EXPECTED_BDF:-0000:00:0a.0}"
WAIT_SECONDS="${GPU_TEST_WAIT_SECONDS:-2700}"
ARTIFACT_DIR="${ARTIFACT_DIR:-test-results}"
mkdir -p "${ARTIFACT_DIR}"
NAMESPACE_CREATED=false

cleanup_namespace() {
    if [[ "${NAMESPACE_CREATED}" == true ]]; then
        oc delete namespace "${NAMESPACE}" --wait=true --timeout=180s >/dev/null 2>&1 || true
    fi
}
trap cleanup_namespace EXIT

fail() {
    echo "GPU DRA smoke failed: $*" >&2
    bash ci/collect-diagnostics.sh --namespace "${NAMESPACE}" || true
    exit 1
}

wait_for_phase() {
    local pod="$1" expected="$2" attempt phase
    for attempt in $(seq 1 "${WAIT_SECONDS}"); do
        phase="$(oc get pod "${pod}" -n "${NAMESPACE}" -o jsonpath='{.status.phase}' 2>/dev/null || true)"
        if [[ "${phase}" == "${expected}" ]]; then
            return 0
        fi
        if [[ "${phase}" == "Failed" || "${phase}" == "Succeeded" ]]; then
            echo "Pod ${pod} reached unexpected terminal phase ${phase}." >&2
            return 1
        fi
        sleep 1
    done
    echo "Timed out after ${WAIT_SECONDS}s waiting for ${pod} to reach ${expected}." >&2
    return 1
}

if oc get namespace "${NAMESPACE}" >/dev/null 2>&1; then
    fail "namespace ${NAMESPACE} already exists; refusing to overwrite it"
fi
oc create namespace "${NAMESPACE}"
NAMESPACE_CREATED=true

cat <<EOF | oc apply -f -
apiVersion: resource.k8s.io/v1
kind: ResourceClaimTemplate
metadata:
  name: gpu-claim
  namespace: ${NAMESPACE}
spec:
  spec:
    devices:
      requests:
        - name: gpu
          exactly:
            deviceClassName: gpu.intel.com
            count: 1
---
apiVersion: v1
kind: Pod
metadata:
  name: gpu-smoke
  namespace: ${NAMESPACE}
spec:
  restartPolicy: Never
  activeDeadlineSeconds: 2400
  resourceClaims:
    - name: gpu
      resourceClaimTemplateName: gpu-claim
  containers:
    - name: gpu-smoke
      image: ${IMAGE}
      imagePullPolicy: IfNotPresent
      command: ["/usr/local/bin/run-probe"]
      env:
        - name: ONEAPI_DEVICE_SELECTOR
          value: "level_zero:gpu"
        - name: EXPECTED_BDF
          value: "${EXPECTED_BDF}"
      resources:
        claims:
          - name: gpu
---
apiVersion: v1
kind: Pod
metadata:
  name: gpu-no-claim-control
  namespace: ${NAMESPACE}
spec:
  restartPolicy: Never
  activeDeadlineSeconds: 2400
  containers:
    - name: gpu-no-claim-control
      image: ${IMAGE}
      imagePullPolicy: IfNotPresent
      command: ["/usr/local/bin/run-probe"]
      env:
        - name: ONEAPI_DEVICE_SELECTOR
          value: "level_zero:gpu"
        - name: EXPECTED_BDF
          value: "${EXPECTED_BDF}"
EOF

echo "Waiting for the DRA workload to complete..."
wait_for_phase gpu-smoke Succeeded || fail "claimed workload did not complete"
gpu_exit_code="$(oc get pod gpu-smoke -n "${NAMESPACE}" -o jsonpath='{.status.containerStatuses[0].state.terminated.exitCode}')"
gpu_logs="$(oc logs pod/gpu-smoke -n "${NAMESPACE}" 2>&1 || true)"
printf '%s\n' "${gpu_logs}"
printf '%s\n' "${gpu_logs}" > "${ARTIFACT_DIR}/gpu-smoke.log"
[[ "${gpu_exit_code}" == "0" ]] || fail "claimed workload exited ${gpu_exit_code:-unknown}"
grep -q 'STRESS TEST PASSED' <<<"${gpu_logs}" || fail "success marker missing from claimed workload"
grep -q 'Failures: 0 / 50' <<<"${gpu_logs}" || fail "probe did not report 50 successful iterations"

echo "Waiting for the no-claim control to reject GPU access..."
wait_for_phase gpu-no-claim-control Failed || fail "no-claim control did not fail as expected"
control_exit_code="$(oc get pod gpu-no-claim-control -n "${NAMESPACE}" -o jsonpath='{.status.containerStatuses[0].state.terminated.exitCode}')"
control_logs="$(oc logs pod/gpu-no-claim-control -n "${NAMESPACE}" 2>&1 || true)"
printf '%s\n' "${control_logs}"
printf '%s\n' "${control_logs}" > "${ARTIFACT_DIR}/gpu-no-claim-control.log"
[[ "${control_exit_code}" == "2" ]] || fail "no-claim control exited ${control_exit_code:-unknown}, expected 2"
grep -q 'render_node_count=0' <<<"${control_logs}" || fail "no-claim control found a render device"

echo "GPU DRA workload and no-claim control passed."
