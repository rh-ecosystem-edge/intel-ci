#!/usr/bin/env bash
set -euo pipefail

: "${KUBECONFIG:?KUBECONFIG must point to the tunneled Intel SNO kubeconfig}"

NAMESPACE="${GPU_OPERATOR_NAMESPACE:-intel-gpu-base-operator}"
CERT_MANAGER_VERSION="${CERT_MANAGER_VERSION:-v1.21.3}"
CHART_VERSION="${INTEL_GPU_CHART_VERSION:-0.4.0}"
OPERATOR_CHART="oci://ghcr.io/intel/intel-gpu-base-operator-chart"
POLICY_CHART="oci://ghcr.io/intel/intel-gpu-base-operator-policy-chart"

echo "Installing cert-manager ${CERT_MANAGER_VERSION}"
if ! oc get deployment/cert-manager -n cert-manager >/dev/null 2>&1; then
    oc apply -f \
        "https://github.com/cert-manager/cert-manager/releases/download/${CERT_MANAGER_VERSION}/cert-manager.yaml"
fi
for deployment in cert-manager cert-manager-cainjector cert-manager-webhook; do
    oc rollout status "deployment/${deployment}" -n cert-manager --timeout=10m
done

echo "Installing Intel GPU Base Operator chart ${CHART_VERSION}"
helm upgrade --install gpu-operator "${OPERATOR_CHART}" \
    --namespace "${NAMESPACE}" \
    --create-namespace \
    --version "${CHART_VERSION}" \
    --set nfd.install=true \
    --set kueue.install=false \
    --timeout 10m

# OpenShift's restricted SCC blocks the NFD worker hostPath mounts. Scope the
# grant to that service account, matching the validated B70 PoC.
for attempt in $(seq 1 60); do
    if oc get serviceaccount/gpu-operator-nfd-worker -n "${NAMESPACE}" >/dev/null 2>&1; then
        break
    fi
    if [[ "${attempt}" == 60 ]]; then
        echo "NFD worker service account was not created." >&2
        oc get pods -n "${NAMESPACE}" -o wide >&2 || true
        exit 1
    fi
    sleep 5
done
oc adm policy add-scc-to-user privileged \
    -z gpu-operator-nfd-worker \
    -n "${NAMESPACE}"

while IFS= read -r resource; do
    [[ -n "${resource}" ]] || continue
    oc rollout status "${resource}" -n "${NAMESPACE}" --timeout=15m
done < <(oc get deployment,daemonset -n "${NAMESPACE}" -o name)

echo "Installing Intel DRA policy chart ${CHART_VERSION}"
helm upgrade --install gpu-policy "${POLICY_CHART}" \
    --namespace "${NAMESPACE}" \
    --version "${CHART_VERSION}" \
    --set resourceRegistration=dra \
    --set useNFDLabeling=true \
    --timeout 10m

oc wait --for=condition=Ready pod --all -n "${NAMESPACE}" --timeout=20m
oc get clusterpolicy gpu-dra

for attempt in $(seq 1 60); do
    if oc get resourceslices.resource.k8s.io \
        -o jsonpath='{range .items[*]}{.spec.driver}{"\n"}{end}' 2>/dev/null \
        | grep -Fxq 'gpu.intel.com'; then
        break
    fi
    if [[ "${attempt}" == 60 ]]; then
        echo "The Intel DRA policy did not publish a ResourceSlice." >&2
        oc get pods -n "${NAMESPACE}" -o wide >&2 || true
        exit 1
    fi
    sleep 5
done

oc get deviceclass gpu.intel.com
oc get deviceclasses.resource.k8s.io
oc get resourceslices.resource.k8s.io -o wide
