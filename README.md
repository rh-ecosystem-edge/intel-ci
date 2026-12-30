# Intel CI

Continuous Integration for Intel GPU workloads on OpenShift. The project contains a generic `kcli` cluster provisioner, CI image/build configuration, and the starting point for Intel GPU validation.

The current hardware and operator validation is a proof of concept (PoC) on OpenShift 4.22.23 using a single-node cluster (SNO) hosted on a remote Beaker machine. The GPU Base Operator and GPU workload flow has been exercised manually; it is not yet an automated Prow test job.

## OpenShift Cluster Provisioner

The provisioner uses `kcli` to create, stop, and delete OpenShift clusters on a local or remote libvirt host. The checked-in example targets a remote SNO setup on B70.

### Quick Start

1. Create a Python environment and install the provisioner dependencies:

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   python -m pip install -r requirements.txt
   ```

2. Copy the example configuration and provide paths to your credentials:

   ```bash
   cp cluster-config.yaml.example cluster-config.yaml
   export PULL_SECRET_PATH="$HOME/keys/pull-secret.json"
   export SSH_KEY_PATH="$HOME/.ssh/id_rsa"
   ```

   Update the exported paths to match your files. The local config file is ignored by Git. Do not commit pull secrets, private keys, or passphrases.

3. Confirm the target host, network, API IP, storage, and available resources in `cluster-config.yaml`, then deploy:

   ```bash
   make cluster-deploy CONFIG_FILE_PATH=cluster-config.yaml
   ```

The provisioner resolves an OpenShift major/minor version such as `4.22` to the latest patch in the configured release channel. Deployment prints the cluster version and access instructions, including kubeconfig paths. It never prints the kubeadmin password.

### Configuration File

`cluster-config.yaml.example` documents the complete schema used by the Intel provisioner. The fields below are required unless marked optional.

| Field | Description |
| --- | --- |
| `ocp_version` | OpenShift version, such as `"4.22"`; the latest matching patch is selected. |
| `pull_secret_path` | Local path to the Red Hat pull secret. `~` and environment variables such as `${PULL_SECRET_PATH}` are expanded. |
| `cluster_name` | Cluster name used by `kcli`. |
| `domain` | Cluster DNS domain. |
| `ctlplanes`, `workers` | Node counts; `1` control plane and `0` workers creates an SNO. |
| `ctlplane`, `worker` | `numcpus` and memory in MiB for each node type. |
| `disk_size` | Node disk size in GiB. |
| `network`, `api_ip` | Libvirt network and API virtual IP. Both are required by this provisioner. Ensure the API IP is reserved or excluded from the network's DHCP pool. |
| `wait_timeout` | Seconds to wait for the cluster API to become ready. |
| `version_channel` | Optional release channel; defaults to `stable`. |
| `remote.host` | Optional remote libvirt host; leave unset or `null` to use local `kcli`. |
| `remote.user` | SSH user on the remote host; defaults to `root`. |
| `remote.sudo` | Whether to use non-interactive `sudo` for host-level operations; defaults to `false`. |
| `remote.ssh_key_path` | Local SSH private-key path used for remote access. For remote deployments, the provisioner derives a missing adjacent `.pub` file from the private key. |
| `remote.prepare_host` | Whether to prepare the remote host; defaults to `true`. Set `false` when libvirt, network, and storage are already configured. |
| `remote.cleanup_ssh_key` | Remove the matching remote VM-access key copy after deleting a cluster; defaults to `false`. Enable only for a dedicated CI key. |
| `remote.libvirt_pool_path` | Optional explicit libvirt image-pool path. |
| `remote.min_free_space_gb` | Optional minimum free space for the selected pool; defaults to 100 GiB. |
| `pci_devices` | Optional list of host PCI addresses to pass through; defaults to an empty list. |

The example uses `PULL_SECRET_PATH` and `SSH_KEY_PATH` placeholders. The provisioner expands these from the environment when it reads the YAML. Use an SSH key that you are authorized to use on the host; encrypted keys need to be unlocked through an SSH agent. The provisioner may copy the configured key to the remote account for VM access, so a dedicated test key is preferable. CI stages the mounted private key into a job-local writable directory and derives its `.pub` file there.

### Local Deployment

For a local libvirt host, set `remote.host: null` in the configuration and ensure `kcli` and libvirt are available on the machine running the provisioner. Then run:

```bash
make cluster-deploy CONFIG_FILE_PATH=cluster-config.yaml
```

### Remote Deployment

For remote deployment, configure `remote.host`, `remote.user`, `remote.sudo`, and `remote.ssh_key_path`. The account must be able to connect over SSH; if host setup requires elevated privileges, configure passwordless sudo and set `remote.sudo: true`.

The example is tailored to a prepared B70 libvirt host. It sets `remote.prepare_host: false` because that host already has its default network and storage pool. For another host, update the host, account, network, API IP, storage, and resource sizing before deployment.

> **Manual cluster debugging:** After deployment, the provisioner copies the kubeadmin password to the remote SSH account with mode `0600`, without printing its contents. For a non-root account, retrieve it interactively with `ssh <remote-user>@<remote-host> 'cat ~/.kube/intel-ci/kubeadmin-password'`. For a root account, the file is `~/kubeadmin-password`. `make cluster-delete` removes the remote password file. Do not add the `cat` command to a Prow step or log it as a job artifact.

### GPU Passthrough

The provisioner accepts PCI addresses in `pci_devices`. The checked-in example targets B70 host PF `0000:54:00.0`; set the list to `[]` for a cluster-only deployment. Before passing through a device, verify on the host that the PF is available and is not owned by another running VM; do not attach a PF that another workload needs.

During the PoC, host PF `0000:54:00.0` appeared inside the SNO guest as `0000:00:0a.0`. The guest address can differ from the host address. The Intel GPU Base Operator then discovered the Arc Pro B70 through DRA.

The B70 example uses the libvirt `default` NAT network and API IP `192.168.122.253`. That address must be excluded from the network's DHCP pool or otherwise reserved before deploying to avoid an address conflict.

### Cluster Commands

```bash
# Deploy and wait for the cluster API
make cluster-deploy CONFIG_FILE_PATH=cluster-config.yaml

# Stop remote cluster VMs while preserving their disks
make cluster-stop CONFIG_FILE_PATH=cluster-config.yaml

# Delete the cluster and its local kcli artifacts
make cluster-delete CONFIG_FILE_PATH=cluster-config.yaml

# Show available Make targets
make help
```

`cluster-stop` is supported for remote hosts. Use `cluster-delete` when you intend to remove the cluster rather than pause it.

## Intel GPU Base Operator PoC

The PoC validated the operator manually on the B70 SNO through DRA discovery and a small GPU workload. The local runbook is kept in the ignored `Docs/` directory.

### Tested Configuration

| Component | PoC configuration/result |
| --- | --- |
| OpenShift | 4.22.23 SNO; node `intel-ci-ctlplane-0.intel-ci.com` Ready, Kubernetes v1.35.9 |
| GPU | Intel Arc Pro B70; host PF `0000:54:00.0`, guest BDF `0000:00:0a.0`, `xe` driver |
| Helm | 4.3.2, installed in the Beaker user's local bin directory |
| cert-manager | 1.21.3; all three deployments Ready |
| Intel charts | GPU Base Operator and policy charts, version 0.4.0 |
| Registration | DRA; NFD enabled; Kueue and Prometheus disabled |

OpenShift's restricted SCC initially blocked the NFD worker's hostPath access. The privileged SCC was granted only to the NFD worker service account in the operator namespace. No broad SCC grant or extra workload SCC was used.

### Validation Result

The operator created DRA DeviceClasses and a healthy ResourceSlice for the Arc Pro B70. The ResourceSlice reported the `xe` driver, PCI ID `0xe223`, guest BDF `0000:00:0a.0`, and 32,656 MiB of GPU memory.

The claimed workload selected the GPU through a `ResourceClaimTemplate` and ran a 2048 × 2048 matrix probe for 50 iterations. It reported `Worst diff: 0.000`, `Failures: 0 / 50`, `STRESS TEST PASSED`, and exit code 0. A control pod with the same image but no DRA claim saw `render_node_count=0` and exited with code 2, as expected.

The validation namespace was deleted after the run. The SNO, Intel operator, DRA driver, XPU Manager, and ResourceSlice remained available. Each e2e job installs the operator stack before running the GPU workload; that workload itself verifies GPU access. Prow step wiring still belongs in `openshift/release` and is a separate change.

### CI and E2E Workflow

Each Prow job should deploy a fresh cluster, install its prerequisites, and then run the selected GPU checks. The release step-registry will orchestrate those phases; the commands below implement the phases in this repository.

```bash
make cluster-operators  # cert-manager, Intel base operator, NFD, and DRA policy
make test-gpu           # 50-iteration workload plus the no-claim control
make must-gather        # cluster/operator/event and workload diagnostics
make must-gather MUST_GATHER=1  # also attempt OpenShift must-gather
```

The `cluster-operators` target is part of every e2e job and must run after cluster deployment and before `test-gpu`. It installs cert-manager `v1.21.3`, Intel charts `0.4.0`, and Helm `4.3.2`, then grants the privileged SCC only to `gpu-operator-nfd-worker` in `intel-gpu-base-operator`. The `test-gpu` target runs the 50-iteration claimed GPU workload and checks that the no-claim control exits with code `2` and sees no render device. The test removes its temporary namespace on exit.

`ci/cluster-runtime.sh` contains reusable step setup and access helpers. Provide SSH key and pull-secret paths separately with `INTEL_CI_SSH_KEY_PATH` and `INTEL_CI_PULL_SECRET_PATH`; defaults are `/var/run/intel-ci/b70_BMG_key` and `/var/run/intel-ci/pull-secret`. The helper copies the key to a private temporary directory and derives its `.pub`, writes a temporary cluster config, fetches the remote kubeconfig, and can open an SSH tunnel. The caller supplies `REMOTE_HOST`; Prow lease acquisition and step wiring are not implemented here. A Prow step or local run can use the helper like this:

```bash
source ci/cluster-runtime.sh
trap intel_ci_cleanup_runtime EXIT
intel_ci_prepare_runtime
intel_ci_write_cluster_config
make cluster-deploy CONFIG_FILE_PATH="${CONFIG_FILE_PATH}"  # deploy step
# Setup and test steps call intel_ci_open_cluster_access before their Make target.
```

For `cluster-delete`, prepare the runtime and config as above, then run `make cluster-delete CONFIG_FILE_PATH="${CONFIG_FILE_PATH}"`; this removes the cluster and the matching remote CI key copy. Keep the temporary key, kubeconfig, and generated config out of uploaded artifacts.

## Current CI Status

`make test` still runs `test-dummy.sh`. The repository contains the cluster provisioner, reusable CI helpers, operator setup, and the GPU workload test. The Prow step-registry/job definitions and automatic lease lifecycle remain separate work in `openshift/release`.

## Requirements

- Python 3.10 or later, `pip`, and `make`
- Python dependencies from `requirements.txt` (`PyYAML` and `semver`)
- `oc` and Helm 4.3.2 or later for GPU setup and test targets
- `kcli` and libvirt on the local host or configured remote host
- SSH access to a remote host; passwordless sudo if `remote.sudo: true`
- A Red Hat pull secret and SSH private key for remote deployment; the provisioner derives the public key when needed
- Adequate free storage and VM resources on the target host

## Resources

- [Intel GPU Base Operator](https://github.com/intel/gpu-base-operator)
- [AMD CI reference project](https://github.com/rh-ecosystem-edge/amd-ci)
- [OpenShift pull secret](https://console.redhat.com/openshift/install/pull-secret)

## Contributing

1. Create a feature branch.
2. Make the change and run the relevant local validation.
3. Open a pull request for review.
