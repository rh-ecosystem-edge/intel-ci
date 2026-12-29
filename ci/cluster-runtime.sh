#!/usr/bin/env bash

# Shared helpers for the Prow step scripts. Source this file; do not execute it.

intel_ci_prepare_runtime() {
    local secret_dir="${INTEL_CI_SECRET_DIR:-/var/run/intel-ci}"
    local mounted_key="${INTEL_CI_SSH_KEY_PATH:-${secret_dir}/b70_BMG_key}"
    local pull_secret="${INTEL_CI_PULL_SECRET_PATH:-${secret_dir}/pull-secret}"

    : "${REMOTE_HOST:?REMOTE_HOST must be supplied by the Boskos lease}"
    : "${REMOTE_USER:=eylevy}"
    : "${OCP_CLUSTER_VERSION:=4.22.23}"
    : "${CLUSTER_NAME:=intel-ci}"
    : "${CLUSTER_DOMAIN:=intel-ci.com}"
    : "${API_IP:=192.168.122.253}"
    : "${PCI_DEVICES:=0000:54:00.0}"

    if [[ ! -r "${mounted_key}" ]]; then
        echo "SSH key is not readable at ${mounted_key}" >&2
        return 1
    fi
    if [[ ! -s "${pull_secret}" ]]; then
        echo "OpenShift pull secret is missing or empty at ${pull_secret}" >&2
        return 1
    fi

    INTEL_CI_WORKDIR="$(mktemp -d "${TMPDIR:-/tmp}/intel-ci.XXXXXXXX")"
    chmod 700 "${INTEL_CI_WORKDIR}"
    SSH_KEY_PATH="${INTEL_CI_WORKDIR}/b70_BMG_key"
    PULL_SECRET_PATH="${pull_secret}"
    cp -- "${mounted_key}" "${SSH_KEY_PATH}"
    chmod 600 "${SSH_KEY_PATH}"

    if ! ssh-keygen -y -f "${SSH_KEY_PATH}" > "${SSH_KEY_PATH}.pub" 2>"${INTEL_CI_WORKDIR}/keygen.err"; then
        echo "Could not derive a public key from the mounted private key." >&2
        cat "${INTEL_CI_WORKDIR}/keygen.err" >&2
        return 1
    fi
    chmod 644 "${SSH_KEY_PATH}.pub"

    export INTEL_CI_WORKDIR SSH_KEY_PATH PULL_SECRET_PATH
    export REMOTE_USER OCP_CLUSTER_VERSION CLUSTER_NAME CLUSTER_DOMAIN API_IP PCI_DEVICES
}

intel_ci_write_cluster_config() {
    : "${INTEL_CI_WORKDIR:?Call intel_ci_prepare_runtime first}"
    : "${REMOTE_HOST:?REMOTE_HOST must be supplied by the Boskos lease}"

    CONFIG_FILE_PATH="${INTEL_CI_WORKDIR}/cluster-config.yaml"
    export CONFIG_FILE_PATH
    python3 - "${CONFIG_FILE_PATH}" <<'PY'
import os
import sys

import yaml

path = sys.argv[1]
config = {
    "ocp_version": os.environ["OCP_CLUSTER_VERSION"],
    "version_channel": "stable",
    "pull_secret_path": os.environ["PULL_SECRET_PATH"],
    "cluster_name": os.environ["CLUSTER_NAME"],
    "domain": os.environ["CLUSTER_DOMAIN"],
    "ctlplanes": 1,
    "workers": 0,
    "ctlplane": {"numcpus": 8, "memory": 32768},
    "worker": {"numcpus": 4, "memory": 16384},
    "disk_size": 120,
    "network": "default",
    "api_ip": os.environ["API_IP"],
    "remote": {
        "host": os.environ["REMOTE_HOST"],
        "user": os.environ["REMOTE_USER"],
        "sudo": True,
        "prepare_host": False,
        "cleanup_ssh_key": True,
        "ssh_key_path": os.environ["SSH_KEY_PATH"],
    },
    "pci_devices": [item.strip() for item in os.environ["PCI_DEVICES"].split(",") if item.strip()],
    "wait_timeout": 3600,
}
with open(path, "w", encoding="utf-8") as stream:
    yaml.safe_dump(config, stream, sort_keys=False)
os.chmod(path, 0o600)
PY
}

intel_ci_open_cluster_access() {
    : "${INTEL_CI_WORKDIR:?Call intel_ci_prepare_runtime first}"
    : "${REMOTE_HOST:?REMOTE_HOST must be supplied by the Boskos lease}"

    local ssh_opts remote_home remote_kubeconfig local_port
    ssh_opts=(
        -i "${SSH_KEY_PATH}"
        -o IdentityAgent=none
        -o IdentitiesOnly=yes
        -o BatchMode=yes
        -o ConnectTimeout=30
        -o StrictHostKeyChecking=no
        -o UserKnownHostsFile=/dev/null
    )
    remote_home="$(ssh "${ssh_opts[@]}" "${REMOTE_USER}@${REMOTE_HOST}" 'printf "%s" "$HOME"')"
    if [[ "${REMOTE_USER}" == "root" ]]; then
        remote_kubeconfig="/root/kubeconfig"
    else
        remote_kubeconfig="${remote_home}/.kube/intel-ci/kubeconfig"
    fi

    KUBECONFIG="${INTEL_CI_WORKDIR}/kubeconfig"
    scp "${ssh_opts[@]}" "${REMOTE_USER}@${REMOTE_HOST}:${remote_kubeconfig}" "${KUBECONFIG}"
    chmod 600 "${KUBECONFIG}"

    local_port="${INTEL_CI_LOCAL_API_PORT:-16443}"
    python3 - "${KUBECONFIG}" "${local_port}" <<'PY'
import sys
from urllib.parse import urlsplit

import yaml

path, port = sys.argv[1:]
with open(path, encoding="utf-8") as stream:
    config = yaml.safe_load(stream)
for cluster in config.get("clusters", []):
    details = cluster.get("cluster", {})
    server = details.get("server", "")
    hostname = urlsplit(server).hostname
    if not hostname:
        raise SystemExit(f"Kubeconfig has an invalid API server URL: {server!r}")
    details["tls-server-name"] = details.get("tls-server-name") or hostname
    details["server"] = f"https://127.0.0.1:{port}"
    details.pop("insecure-skip-tls-verify", None)
if not config.get("clusters"):
    raise SystemExit("Kubeconfig contains no clusters")
with open(path, "w", encoding="utf-8") as stream:
    yaml.safe_dump(config, stream, sort_keys=False)
PY

    ssh "${ssh_opts[@]}" -o ExitOnForwardFailure=yes -N \
        -L "${local_port}:${API_IP}:6443" "${REMOTE_USER}@${REMOTE_HOST}" \
        >"${INTEL_CI_WORKDIR}/ssh-tunnel.log" 2>&1 &
    INTEL_CI_TUNNEL_PID=$!
    export KUBECONFIG INTEL_CI_TUNNEL_PID

    local attempt
    for attempt in $(seq 1 60); do
        if curl --silent --show-error --insecure --fail \
            "https://127.0.0.1:${local_port}/readyz" 2>/dev/null | grep -q '^ok$'; then
            oc whoami >/dev/null
            return 0
        fi
        if ! kill -0 "${INTEL_CI_TUNNEL_PID}" 2>/dev/null; then
            break
        fi
        sleep 2
    done
    cat "${INTEL_CI_WORKDIR}/ssh-tunnel.log" >&2 || true
    echo "Could not establish an API tunnel to the Intel SNO." >&2
    return 1
}

intel_ci_cleanup_runtime() {
    if [[ -n "${INTEL_CI_TUNNEL_PID:-}" ]]; then
        kill "${INTEL_CI_TUNNEL_PID}" 2>/dev/null || true
        wait "${INTEL_CI_TUNNEL_PID}" 2>/dev/null || true
        unset INTEL_CI_TUNNEL_PID
    fi
    if [[ -n "${INTEL_CI_WORKDIR:-}" && "${INTEL_CI_WORKDIR}" == "${TMPDIR:-/tmp}"/intel-ci.* ]]; then
        rm -rf -- "${INTEL_CI_WORKDIR}"
        unset INTEL_CI_WORKDIR SSH_KEY_PATH PULL_SECRET_PATH CONFIG_FILE_PATH KUBECONFIG
    fi
}
