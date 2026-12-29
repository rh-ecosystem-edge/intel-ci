"""
Deploy OpenShift cluster using kcli.
Supports both local and remote libvirt hosts.
Default topology is SNO (Single Node OpenShift): 1 control plane, 0 workers.
"""

import shutil
import hashlib
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from common import DeployError, run
from config import DEFAULT_MIN_FREE_SPACE_GB, get_cluster_topology_description
from kcli_preflight import ensure_kcli_installed, ensure_pull_secret_exists, ensure_kcli_config
from shared.oc_runner import OcRunner, LocalOcRunner, RemoteOcRunner
from vm import shutdown_vms, start_vms, fix_container_storage, attach_pci_devices, destroy_vm


def _key_fingerprint(path: Path) -> Optional[str]:
    result = subprocess.run(["ssh-keygen", "-lf", str(path)], capture_output=True, text=True, check=False)
    fields = result.stdout.split()
    return fields[1] if result.returncode == 0 and len(fields) >= 2 else None


def ensure_ssh_public_key_path(private_key_path: str) -> str:
    """Create or validate the public key next to the configured private key."""
    private_key = Path(private_key_path).expanduser()
    public_key = Path(f"{private_key}.pub")
    if not private_key.is_file():
        raise DeployError(f"Configured SSH private key not found: {private_key}")
    if not public_key.is_file():
        result = subprocess.run(
            ["ssh-keygen", "-y", "-f", str(private_key)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0 or not result.stdout.strip():
            details = result.stderr.strip() or "ssh-keygen returned no public key"
            raise DeployError(f"Could not derive public key from {private_key}: {details}")
        try:
            public_key.write_text(result.stdout.rstrip() + "\n", encoding="utf-8")
            public_key.chmod(0o644)
        except OSError as exc:
            raise DeployError(
                f"Could not write derived public key {public_key}; use a writable runtime copy of the private key."
            ) from exc
    private_fingerprint = _key_fingerprint(private_key)
    public_fingerprint = _key_fingerprint(public_key)
    if not private_fingerprint or private_fingerprint != public_fingerprint:
        raise DeployError(
            f"SSH public key {public_key} does not match private key {private_key}."
        )
    return str(public_key)


def push_ssh_key_to_remote(host: str, user: str) -> None:
    """Copy or reuse the configured VM-access key on the remote host."""
    from shared.ssh import ssh_key_path, scp_cmd, ssh_cmd
    from remote import get_remote_home

    local_key = Path(ssh_key_path).expanduser() if ssh_key_path else Path.home() / ".ssh" / "id_rsa"
    if not local_key.is_file():
        print("  No SSH key to push — skipping.")
        return

    local_digest = hashlib.sha256(local_key.read_bytes()).hexdigest()
    remote_home = get_remote_home(host, user)
    remote_ssh_dir = f"{remote_home}/.ssh"
    remote_key = f"{remote_ssh_dir}/{local_key.name}"
    exists = ssh_cmd(
        host, user,
        f"test -e {shlex.quote(remote_key)} || test -e {shlex.quote(remote_key + '.pub')}",
        check=False, as_user=True,
    )
    if exists.returncode == 0:
        remote_digest = ssh_cmd(
            host, user, f"sha256sum {shlex.quote(remote_key)}", check=False, as_user=True
        )
        fields = remote_digest.stdout.split()
        if remote_digest.returncode == 0 and fields and fields[0] == local_digest:
            print("  Remote VM-access key already matches; reusing it.")
            return
        raise DeployError(
            f"A different remote SSH key already exists at {remote_key}. "
            "Resolve that key conflict before deploying."
        )

    print(f"Copying SSH key to {user}@{host}:{remote_key} for VM access")
    ssh_cmd(
        host, user,
        f"mkdir -p {shlex.quote(remote_ssh_dir)} && chmod 700 {shlex.quote(remote_ssh_dir)}",
        as_user=True,
    )
    scp_cmd(str(local_key), f"{user}@{host}:{remote_key}")
    ssh_cmd(host, user, f"chmod 600 {shlex.quote(remote_key)}", as_user=True)
    ssh_cmd(
        host, user,
        f"ssh-keygen -y -f {shlex.quote(remote_key)} > {shlex.quote(remote_key + '.pub')} 2>/dev/null "
        f"&& chmod 644 {shlex.quote(remote_key + '.pub')}",
        as_user=True,
    )
def build_kcli_params(params: Dict[str, str]) -> List[str]:
    """
    Build kcli -P parameter arguments from params dict.

    Returns:
        List of ["-P", "key=value", "-P", "key2=value2", ...]
    """
    args = []
    for key, value in params.items():
        args.extend(["-P", f"{key}={value}"])
    return args


def deploy_cluster(
    params: Dict[str, Any],
    remote_host: Optional[str],
    remote_user: str,
    wait_timeout: int,
    ssh_key: Optional[str],
    pci_devices: Optional[List[str]],
    libvirt_pool_path: Optional[str] = None,
    min_free_space_gb: float = DEFAULT_MIN_FREE_SPACE_GB,
    prepare_host: bool = True,
) -> str:
    """
    Main deployment flow, driven by the kcli parameters.

    Deploys the cluster and waits for it to be ready. Operator installation
    and test execution are managed by later CI steps.

    Args:
        params: Parameters dictionary (from config.get_kcli_params)
        remote_host: Remote libvirt host (None for local deployment)
        remote_user: SSH user for remote host
        wait_timeout: Timeout in seconds for cluster ready (remote only)
        ssh_key: Path to SSH private key file (optional)
        pci_devices: List of PCI device addresses for passthrough (e.g., ["0000:b3:00.0"])
        libvirt_pool_path: Optional explicit override for the libvirt default storage
            pool directory. Leave unset to auto-select the mount with the most free space.
        min_free_space_gb: Minimum free space (GB) required for a storage location

    Returns:
        The actual deployed OCP version string (e.g. "4.22.1").
    """
    ensure_kcli_installed()

    cluster_name = params["cluster"]
    api_ip = params["api_ip"]
    domain = params["domain"]
    ctlplanes = int(params["ctlplanes"])
    workers = int(params["workers"])

    # Remove existing kcli cluster artifacts directory, if present
    clusters_dir = Path.home() / ".kcli" / "clusters" / cluster_name
    if clusters_dir.is_dir():
        print(f"Removing existing kcli cluster artifacts directory: {clusters_dir}")
        shutil.rmtree(clusters_dir)

    pull_secret_path_str = params.get("pull_secret", "")
    if not pull_secret_path_str:
        raise DeployError("Missing 'pull_secret' in parameters.")
    pull_secret_path = Path(pull_secret_path_str)

    ensure_pull_secret_exists(pull_secret_path)

    # Handle remote vs local deployment
    if remote_host:
        return deploy_remote(
            params=params,
            cluster_name=cluster_name,
            api_ip=api_ip,
            domain=domain,
            ctlplanes=ctlplanes,
            workers=workers,
            remote_host=remote_host,
            remote_user=remote_user,
            wait_timeout=wait_timeout,
            ssh_key=ssh_key,
            pci_devices=pci_devices,
            libvirt_pool_path=libvirt_pool_path,
            min_free_space_gb=min_free_space_gb,
            prepare_host=prepare_host,
        )
    else:
        return deploy_local(
            params=params,
            ctlplanes=ctlplanes,
            workers=workers,
        )


def get_deployed_cluster_version(oc: OcRunner) -> str:
    """Query the actual OCP version running on the cluster.

    Works with both LocalOcRunner and RemoteOcRunner.
    Returns the version string (e.g. "4.22.1") or empty string on failure.
    """
    result = oc.oc("get", "clusterversion", "version", "--no-headers", timeout=30)
    if result.returncode != 0 or not result.stdout:
        print(f"  Warning: failed to query cluster version (rc={result.returncode})")
        return ""
    # Output format: NAME VERSION AVAILABLE PROGRESSING SINCE STATUS
    parts = result.stdout.strip().split()
    if len(parts) >= 2:
        return parts[1]
    return ""


def deploy_local(
    params: Dict[str, Any],
    ctlplanes: int,
    workers: int,
) -> str:
    """Deploy OpenShift cluster locally using kcli.

    Returns the actual deployed OCP version (e.g. "4.22.1").
    """
    ensure_kcli_config()

    topology = get_cluster_topology_description(ctlplanes, workers)

    # Build kcli command with all parameters via -P flags
    kcli_cmd = ["kcli", "create", "cluster", "openshift"]
    kcli_cmd.extend(build_kcli_params(params))

    print(f"\nStarting OpenShift deployment [{topology}] with kcli...")
    print(f"  kcli command: {' '.join(kcli_cmd)}")
    run(kcli_cmd, check=True)

    cluster_name = params["cluster"]
    kubeconfig = Path.home() / ".kcli" / "clusters" / cluster_name / "auth" / "kubeconfig"
    oc = LocalOcRunner(str(kubeconfig))
    actual_version = get_deployed_cluster_version(oc)
    print(f"\nOpenShift deployment [{topology}] command has completed. (version: {actual_version})")
    return actual_version


def _destroy_stale_bootstraps(
    remote_host: str,
    remote_user: str,
    cluster_name: str,
) -> None:
    """Destroy any bootstrap VMs from other clusters on the host.

    All clusters share the same API VIP via keepalived. A stale bootstrap
    from a previous deployment will compete for the VIP and prevent the
    new cluster's control plane from fetching its ignition config.
    """
    from shared.ssh import ssh_cmd

    r = ssh_cmd(remote_host, remote_user, "virsh list --all --name", check=False)
    if r.returncode != 0 or not r.stdout:
        return

    current_bootstrap = f"{cluster_name}-bootstrap"
    for line in r.stdout.strip().splitlines():
        vm = line.strip()
        if vm and vm.endswith("-bootstrap") and vm != current_bootstrap:
            print(f"  Destroying stale bootstrap VM: {vm}")
            destroy_vm(remote_host, remote_user, vm)


def deploy_remote(
    params: Dict[str, Any],
    cluster_name: str,
    api_ip: str,
    domain: str,
    ctlplanes: int,
    workers: int,
    remote_host: str,
    remote_user: str,
    wait_timeout: int,
    ssh_key: Optional[str] = None,
    pci_devices: Optional[List[str]] = None,
    libvirt_pool_path: Optional[str] = None,
    min_free_space_gb: float = DEFAULT_MIN_FREE_SPACE_GB,
    prepare_host: bool = True,
) -> str:
    """Deploy OpenShift cluster on a remote libvirt host.

    Returns the actual deployed OCP version (e.g. "4.22.1").
    """
    from remote import (
        setup_remote_libvirt,
        ensure_host_pci_passthrough,
        configure_kcli_remote_client,
        cleanup_remote_cluster_access,
        setup_remote_cluster_access,
        wait_for_cluster_ready,
        get_cluster_status,
        print_access_instructions,
        set_ssh_key_path,
    )

    topology = get_cluster_topology_description(ctlplanes, workers)

    if ssh_key:
        set_ssh_key_path(ssh_key)
        params = dict(params)
        params["pub_key"] = ensure_ssh_public_key_path(ssh_key)
        print(f"Using SSH key: {ssh_key}")

    print(f"\n{'='*60}")
    print(f"Remote OpenShift Deployment [{topology}]")
    print(f"{'='*60}")
    print(f"Remote Host: {remote_user}@{remote_host}")
    print(f"Cluster Name: {cluster_name}")
    print(f"Topology: {topology}")
    print(f"API IP: {api_ip}")
    print(f"Domain: {domain}")
    print(f"Wait Timeout: {wait_timeout}s")
    if ssh_key:
        print(f"SSH Key: {ssh_key}")
    print(f"{'='*60}\n")

    # Step 1: Setup remote host (idempotent)
    print("Step 1: Setting up remote host...")
    remote_oc_path = setup_remote_libvirt(
        remote_host, remote_user,
        libvirt_pool_path=libvirt_pool_path,
        min_free_space_gb=min_free_space_gb,
        prepare_host=prepare_host,
    )

    # Step 1b: Ensure PCI passthrough is enabled on the host (may reboot)
    if pci_devices:
        print("\nStep 1b: Ensuring PCI passthrough is enabled on host...")
        ensure_host_pci_passthrough(remote_host, remote_user, pci_devices)

    # Step 2: Configure kcli client
    print("\nStep 2: Configuring kcli client...")
    kcli_client = configure_kcli_remote_client(remote_host, remote_user)

    print("\nStep 2b: Ensuring VM access key on the remote host...")
    push_ssh_key_to_remote(remote_host, remote_user)

    # Step 3: Clean up any existing cluster
    print(f"\nStep 3: Cleaning up any existing cluster '{cluster_name}'...")
    cleanup_remote_cluster_access(
        remote_host,
        remote_user,
        cluster_name,
        ssh_key=ssh_key,
        cleanup_ssh_key=False,
    )
    _destroy_stale_bootstraps(remote_host, remote_user, cluster_name)
    run(["kcli", "-C", kcli_client, "delete", "cluster", cluster_name, "--yes"], check=False)
    clusters_dir = Path.home() / ".kcli" / "clusters" / cluster_name
    if clusters_dir.is_dir():
        shutil.rmtree(clusters_dir)

    # Step 4: Deploy the cluster
    print(f"\nStep 4: Deploying OpenShift cluster [{topology}]...")
    print("Starting kcli deployment (monitoring will be done via remote host)...")

    kcli_cmd = ["kcli", "-C", kcli_client, "create", "cluster", "openshift"]
    kcli_cmd.extend(build_kcli_params(params))

    print(f"  kcli command: {' '.join(kcli_cmd)}")
    print("\n  Starting kcli in background...")

    kcli_process = subprocess.Popen(
        kcli_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    expected_vms = ctlplanes + workers + 1
    min_vms_to_proceed = 2

    # Step 5: Wait for VMs to be deployed
    print("\nStep 5: Waiting for VMs to be deployed...")
    vm_wait_timeout = 600
    vm_wait_start = time.time()
    while True:
        if kcli_process.poll() is not None:
            stdout, _ = kcli_process.communicate()
            if kcli_process.returncode != 0:
                print(f"\n✗ kcli process exited with code {kcli_process.returncode}")
                print("kcli output:")
                print(stdout)
                raise DeployError(f"kcli deployment failed with exit code {kcli_process.returncode}")

        result = run(["kcli", "-C", kcli_client, "list", "vm"], check=False, capture_output=True)
        vm_count = result.stdout.count(f"{cluster_name}-")

        if vm_count >= min_vms_to_proceed:
            print(f"  VMs deployed: {vm_count} VMs found (expecting {expected_vms} total)")
            break

        elapsed = int(time.time() - vm_wait_start)
        if elapsed >= vm_wait_timeout:
            try:
                kcli_process.terminate()
                stdout, _ = kcli_process.communicate(timeout=5)
                print("\nkcli output:")
                print(stdout)
            except Exception:
                pass
            raise DeployError("Timeout waiting for VMs to be deployed (10 minutes)")

        if elapsed % 30 == 0 or vm_count > 0:
            print(f"  Waiting for VMs... ({elapsed}s elapsed, found {vm_count} VMs, expecting {expected_vms})")
        time.sleep(10)

    print("\nVMs on remote host:")
    run(["kcli", "-C", kcli_client, "list", "vm"], check=False)

    # Step 5b/5c: PCI attachment + container storage fix.
    # Both need the VM shut off. When PCI devices are requested the
    # attach_pci_devices helper already shuts down the VM, so we hook
    # the storage fix into that window via pre_start_hook. Without PCI
    # devices we shut down/start the VMs ourselves.
    if pci_devices:
        print("\nStep 5b: Attaching PCI devices to control plane VM...")
        ctlplane_vm = f"{cluster_name}-ctlplane-0"
        attach_pci_devices(
            remote_host, remote_user, ctlplane_vm, pci_devices,
            pre_start_hook=lambda: fix_container_storage(
                remote_host, remote_user, cluster_name, ctlplanes,
                install_tools=prepare_host
            ),
        )
    else:
        shutdown_vms(remote_host, remote_user, cluster_name, ctlplanes)
        fix_container_storage(
            remote_host, remote_user, cluster_name, ctlplanes,
            install_tools=prepare_host,
        )
        start_vms(remote_host, remote_user, cluster_name, ctlplanes)

    # Step 6: Setup remote cluster access
    print("\nStep 6: Setting up remote cluster access...")
    remote_kubeconfig = setup_remote_cluster_access(
        remote_host, remote_user, cluster_name, api_ip, domain
    )

    # Kill kcli process
    print("\nStopping kcli monitoring (we'll monitor via remote host)...")
    kcli_process.terminate()
    try:
        kcli_process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        kcli_process.kill()

    # Step 7: Wait for cluster to be ready
    print(f"\nStep 7: Waiting for cluster to be ready...")
    wait_for_cluster_ready(
        remote_host, remote_user, api_ip, wait_timeout,
        kubeconfig_path=remote_kubeconfig, oc_path=remote_oc_path,
    )

    # Final status
    print("\n" + "=" * 60)
    print("CLUSTER STATUS")
    print("=" * 60)
    status = get_cluster_status(
        remote_host, remote_user, remote_kubeconfig, remote_oc_path
    )
    print(status)

    print_access_instructions(
        host=remote_host,
        user=remote_user,
        cluster_name=cluster_name,
        api_ip=api_ip,
        domain=domain,
        kcli_client=kcli_client,
        remote_kubeconfig=remote_kubeconfig,
        oc_path=remote_oc_path,
    )

    oc = RemoteOcRunner(
        remote_host, remote_user, remote_kubeconfig, remote_oc_path
    )
    actual_version = get_deployed_cluster_version(oc)
    print(f"\nDeployment completed successfully! (version: {actual_version})")
    return actual_version
