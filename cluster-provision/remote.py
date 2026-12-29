"""
Remote host management for SNO deployment.
Handles setup, configuration, and monitoring of remote libvirt hosts.

Reference: https://kcli.readthedocs.io/en/latest/#prerequisites
"""

from __future__ import annotations

import os
import hashlib
import re
import shlex
import subprocess
import time
from pathlib import Path
from typing import Optional

from common import DeployError, run
from config import DEFAULT_MIN_FREE_SPACE_GB
import shared.ssh as _ssh_mod
from shared.ssh import (
    set_ssh_key_path,
    get_ssh_opts,
    ssh_cmd,
    scp_cmd,
)


def check_ssh_connectivity(host: str, user: str) -> tuple[bool, str]:
    """
    Check if we can connect to the remote host via SSH.
    Returns (success, error_message).
    """
    try:
        result = ssh_cmd(host, user, "echo 'ok'", check=False)
        if result.returncode == 0 and "ok" in result.stdout:
            return True, ""

        # Connection failed, return the error
        error_msg = f"SSH connection failed (exit code {result.returncode})"
        if result.stderr:
            error_msg += f"\nSTDERR: {result.stderr.strip()}"
        if result.stdout:
            error_msg += f"\nSTDOUT: {result.stdout.strip()}"
        return False, error_msg
    except subprocess.TimeoutExpired as e:
        return False, f"SSH connection timed out after {e.timeout}s"
    except Exception as e:
        return False, f"SSH connection failed: {str(e)}"


def _resolve_vfio_ids(
    host: str, user: str, pci_devices: list[str]
) -> list[str]:
    """Resolve PCI bus addresses to vendor:device IDs on the remote host.

    Validates each address format, then queries ``lspci`` to obtain the
    vendor:device ID (for example, ``1234:abcd``).

    Returns:
        De-duplicated list of vendor:device ID strings.
    """
    pci_addr_re = re.compile(
        r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]$"
    )

    vfio_ids: list[str] = []
    for addr in pci_devices:
        if not pci_addr_re.match(addr):
            raise DeployError(
                f"Invalid PCI address format: '{addr}'. "
                f"Expected format: 0000:b3:00.0"
            )
        result = ssh_cmd(host, user, f"lspci -ns {addr}", check=False)
        if result.returncode != 0 or not result.stdout.strip():
            raise DeployError(f"PCI device {addr} not found on host {host}")
        # lspci -ns output example: "b3:00.0 0300: 1002:740f (rev c8)"
        match = re.search(r"[\da-fA-F]{4}:[\da-fA-F]{4}", result.stdout)
        if not match:
            raise DeployError(
                f"Could not parse vendor:device ID from lspci output for {addr}: "
                f"{result.stdout.strip()}"
            )
        vid = match.group(0)
        if vid not in vfio_ids:
            vfio_ids.append(vid)

    return vfio_ids


def _get_required_iommu_params(
    host: str, user: str, vfio_ids: list[str]
) -> list[str]:
    """Build the list of kernel parameters required for PCI passthrough.

    Detects the CPU vendor to choose ``intel_iommu=on`` or ``amd_iommu=on``.
    """
    cpu_info = ssh_cmd(host, user, "grep -m1 vendor_id /proc/cpuinfo", check=True).stdout
    if "AuthenticAMD" in cpu_info:
        iommu_param = "amd_iommu=on"
    else:
        iommu_param = "intel_iommu=on"

    return [
        iommu_param,
        "iommu=pt",
        "rd.driver.pre=vfio-pci",
        f"vfio-pci.ids={','.join(vfio_ids)}",
    ]


def _reboot_and_wait(host: str, user: str, timeout: int = 300) -> None:
    """Reboot the remote host and wait for it to come back.

    Waits for SSH to fail (host going down), then waits for SSH to
    succeed (host back up).
    """
    ssh_cmd(host, user, "reboot", check=False)

    start = time.time()

    print("  Waiting for host to go down...")
    while time.time() - start < timeout:
        time.sleep(5)
        ok, _ = check_ssh_connectivity(host, user)
        if not ok:
            print("  Host is down.")
            break
    else:
        raise DeployError(
            f"Host {host} did not go down after reboot within {timeout}s"
        )

    start = time.time()
    print("  Waiting for host to come back...")
    while time.time() - start < timeout:
        time.sleep(15)
        ok, _ = check_ssh_connectivity(host, user)
        if ok:
            break
        elapsed = int(time.time() - start)
        print(f"  Waiting for host to come back... ({elapsed}s)")
    else:
        raise DeployError(
            f"Host {host} did not come back after reboot within {timeout}s"
        )


def ensure_host_pci_passthrough(
    host: str, user: str, pci_devices: list[str]
) -> None:
    """Ensure IOMMU and vfio-pci kernel parameters are set on the remote host.

    Checks ``/proc/cmdline`` for the required parameters.  If any are missing,
    updates the kernel command line via ``grubby`` and reboots the host.

    Any pre-existing ``vfio-pci.ids`` value is replaced with the new one so
    that repeated invocations with different devices never create duplicates.
    """
    print(f"  Checking PCI passthrough configuration on {host}...")

    vfio_ids = _resolve_vfio_ids(host, user, pci_devices)
    required_params = _get_required_iommu_params(host, user, vfio_ids)

    cmdline_tokens = ssh_cmd(host, user, "cat /proc/cmdline", check=True).stdout.split()
    missing = [p for p in required_params if p not in cmdline_tokens]

    if not missing:
        print("  PCI passthrough already configured, no reboot needed.")
        return

    # Remove stale vfio-pci.ids only when it differs from the desired value
    vfio_param = required_params[-1]  # "vfio-pci.ids=..."
    old_vfio = [t for t in cmdline_tokens if t.startswith("vfio-pci.ids=")]
    if old_vfio and old_vfio[0] != vfio_param:
        ssh_cmd(
            host, user,
            f"grubby --update-kernel=ALL --remove-args='{old_vfio[0]}'",
            check=True,
        )
        if vfio_param not in missing:
            missing.append(vfio_param)

    print(f"  Missing kernel parameters: {' '.join(missing)}")
    print("  Updating kernel command line via grubby...")

    grubby_args = " ".join(missing)
    ssh_cmd(
        host, user,
        f"grubby --update-kernel=ALL --args='{grubby_args}'",
        check=True,
    )

    print("  Rebooting host to apply kernel parameters...")
    _reboot_and_wait(host, user)

    new_cmdline_tokens = ssh_cmd(host, user, "cat /proc/cmdline", check=True).stdout.split()
    still_missing = [p for p in required_params if p not in new_cmdline_tokens]
    if still_missing:
        raise DeployError(
            f"Kernel parameters missing after reboot: {' '.join(still_missing)}\n"
            f"Current cmdline: {' '.join(new_cmdline_tokens)}"
        )

    print("  PCI passthrough enabled successfully.")


# Filesystem types to ignore when looking for a real, persistent mount point
# to place the libvirt storage pool on.
_NON_STORAGE_FS_TYPES = (
    "tmpfs", "devtmpfs", "squashfs", "overlay", "iso9660",
    "proc", "sysfs", "devpts", "cgroup", "cgroup2", "autofs",
    "mqueue", "tracefs", "debugfs", "hugetlbfs", "pstore", "bpf",
    "configfs", "securityfs",
)


def _get_free_space_gb(host: str, user: str, path: str) -> float:
    """Return the free space (in GB) on the filesystem containing `path`."""
    result = ssh_cmd(host, user, f"df -B1 --output=avail {shlex.quote(path)} 2>/dev/null", check=False)
    if result.returncode != 0:
        return 0.0
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if len(lines) < 2:
        return 0.0
    try:
        return int(lines[1]) / (1024 ** 3)
    except ValueError:
        return 0.0


def select_storage_mount(host: str, user: str, min_required_gb: float) -> str:
    """
    Inspect the real mounted filesystems on the remote host and return the
    directory to use as the base for the libvirt default storage pool.

    Picks whichever real mount point currently has the most free space and
    targets a "libvirt/images" subdirectory under it (or the plain default,
    /var/lib/libvirt/images, if root itself happens to be the winner). This
    makes pool placement adapt automatically to any machine's partition
    layout, without needing to know it in advance.

    Always picks the objectively largest candidate rather than settling for
    "good enough" on root: since the pool is never auto-migrated later (see
    MGMT-23421), this initial placement is effectively permanent, so it's
    worth maximizing the runway rather than risking hitting the limit sooner
    on a smaller partition that merely cleared the minimum.
    """
    exclude_args = " ".join(f"-x {fstype}" for fstype in _NON_STORAGE_FS_TYPES)
    df_result = ssh_cmd(
        host, user,
        f"df -B1 --output=target,avail,fstype {exclude_args} 2>/dev/null",
        check=False
    )
    if df_result.returncode != 0 or not df_result.stdout.strip():
        raise DeployError(f"Failed to inspect disk space on {host}: {df_result.stderr}")

    candidates: list[tuple[str, float]] = []
    for line in df_result.stdout.splitlines()[1:]:  # skip header
        parts = line.split()
        if len(parts) < 2:
            continue
        mount_point, avail_bytes = parts[0], parts[1]
        try:
            avail_gb = int(avail_bytes) / (1024 ** 3)
        except ValueError:
            continue
        candidates.append((mount_point, avail_gb))

    if not candidates:
        raise DeployError(f"No usable mount points found on {host} to place the storage pool.")

    best_mount, best_avail_gb = max(candidates, key=lambda item: item[1])
    if best_avail_gb < min_required_gb:
        raise DeployError(
            f"No storage location on {host} has the required "
            f"{min_required_gb}GB free; best candidate has {best_avail_gb:.0f}GB."
        )

    if best_mount == "/":
        print(f"  Root partition has the most free space ({best_avail_gb:.0f}GB); using default location.")
        return "/var/lib/libvirt/images"

    target_path = f"{best_mount.rstrip('/')}/libvirt/images"
    print(f"  Selected {best_mount} as storage location ({best_avail_gb:.0f}GB free).")
    return target_path


def get_remote_home(host: str, user: str) -> str:
    """Return the home directory recorded for the remote SSH account."""
    result = ssh_cmd(
        host, user, f"getent passwd {shlex.quote(user)}", check=False, as_user=True
    )
    fields = result.stdout.strip().split(":")
    if result.returncode != 0 or len(fields) < 6 or not fields[5].startswith("/"):
        raise DeployError(f"Could not determine the home directory for {user}@{host}")
    return fields[5]


def ensure_remote_libvirt_groups(host: str, user: str) -> None:
    """Ensure the SSH account can access libvirt's system connection."""
    if user == "root":
        return

    groups_result = ssh_cmd(host, user, "id -nG", check=False, as_user=True)
    if groups_result.returncode != 0:
        raise DeployError(f"Could not inspect supplementary groups for {user}@{host}")
    current_groups = set(groups_result.stdout.split())
    missing = {"qemu", "libvirt"} - current_groups
    if not missing:
        return

    missing_groups = []
    for group in sorted(missing):
        check = ssh_cmd(host, user, f"getent group {shlex.quote(group)}", check=False, as_user=True)
        if check.returncode != 0:
            missing_groups.append(group)
    if missing_groups:
        raise DeployError(
            "Remote libvirt group(s) are missing: " + ", ".join(missing_groups)
            + ". Install/configure libvirt groups on the host first."
        )

    group_list = ",".join(sorted(missing))
    print(f"  Adding {user} to remote libvirt group(s): {group_list} (persistent host change).")
    result = ssh_cmd(
        host, user,
        f"usermod -aG {shlex.quote(group_list)} {shlex.quote(user)}",
        check=False,
    )
    if result.returncode != 0:
        raise DeployError(
            f"Could not add {user} to {group_list}; verify remote.sudo is enabled "
            f"and the account can run sudo -n. {result.stderr.strip()}"
        )

    # OpenSSH may keep an old ControlMaster with stale supplementary groups.
    _ssh_mod.close_ssh_multiplexing(host, user)
    updated = ssh_cmd(host, user, "id -nG", check=False, as_user=True)
    if updated.returncode != 0 or not {"qemu", "libvirt"}.issubset(updated.stdout.split()):
        raise DeployError(
            f"{user} was added to libvirt groups, but the new membership is not visible. "
            "Reconnect to the host and retry."
        )


def ensure_remote_oc(host: str, user: str, prepare_host: bool) -> str:
    """Ensure oc is available and return its absolute remote path."""
    if prepare_host:
        result = ssh_cmd(host, user, "command -v oc", check=False)
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip().splitlines()[0]
        print("  Installing oc client in /usr/local/bin...")
        ssh_cmd(
            host, user,
            "curl -sL https://mirror.openshift.com/pub/openshift-v4/x86_64/clients/ocp/stable/openshift-client-linux.tar.gz | tar xzf - -C /usr/local/bin oc kubectl",
        )
        return "/usr/local/bin/oc"

    home = get_remote_home(host, user)
    oc_path = f"{home}/.local/bin/oc"
    check = ssh_cmd(
        host, user, f"test -x {shlex.quote(oc_path)}", check=False, as_user=True
    )
    if check.returncode == 0:
        return oc_path

    print(f"  Installing oc client for {user} in {home}/.local/bin...")
    install = (
        f"mkdir -p {shlex.quote(home + '/.local/bin')} && "
        "curl -fsSL https://mirror.openshift.com/pub/openshift-v4/x86_64/clients/ocp/stable/openshift-client-linux.tar.gz "
        f"| tar xzf - -C {shlex.quote(home + '/.local/bin')} oc kubectl"
    )
    result = ssh_cmd(host, user, install, check=False, as_user=True, timeout=300)
    if result.returncode != 0:
        raise DeployError(f"Could not install oc for {user}@{host}: {result.stderr.strip()}")
    return oc_path


def _validate_prepared_libvirt_host(
    host: str, user: str, min_free_space_gb: float, expected_pool_path: Optional[str] = None
) -> str:
    """Validate existing libvirt prerequisites without changing host services."""
    virsh = ssh_cmd(host, user, "command -v virsh", check=False)
    if virsh.returncode != 0:
        raise DeployError("remote.prepare_host is false, but virsh is not installed on the host")

    ensure_remote_libvirt_groups(host, user)

    network = ssh_cmd(host, user, "virsh -c qemu:///system net-info default", check=False)
    if network.returncode != 0 or not re.search(r"^Active:\s+yes\s*$", network.stdout, re.M):
        raise DeployError(
            "The libvirt 'default' network must already exist and be active when "
            "remote.prepare_host is false."
        )

    pool = ssh_cmd(host, user, "virsh -c qemu:///system pool-info default", check=False)
    if pool.returncode != 0 or not re.search(r"^State:\s+running\s*$", pool.stdout, re.M):
        raise DeployError(
            "The libvirt 'default' storage pool must already exist and be active "
            "when remote.prepare_host is false."
        )
    dumpxml = ssh_cmd(host, user, "virsh -c qemu:///system pool-dumpxml default", check=False)
    match = re.search(r"<path>(.*?)</path>", dumpxml.stdout)
    if dumpxml.returncode != 0 or not match:
        raise DeployError("Could not read the path for libvirt's default storage pool")
    path = match.group(1).rstrip("/")
    if expected_pool_path and path != expected_pool_path.rstrip("/"):
        raise DeployError(
            f"The existing default storage pool uses {path}, but remote.libvirt_pool_path "
            f"requests {expected_pool_path}. Set prepare_host: true to reconfigure it, "
            "or remove the override to preserve the existing pool."
        )
    free_gb = _get_free_space_gb(host, user, path)
    if free_gb < min_free_space_gb:
        raise DeployError(
            f"The existing libvirt storage pool at {path} has {free_gb:.0f}GB free; "
            f"at least {min_free_space_gb:.0f}GB is required."
        )
    print(f"  Existing default network and storage pool verified ({free_gb:.0f}GB free).")
    return path


def setup_remote_libvirt(
    host: str,
    user: str,
    libvirt_pool_path: Optional[str] = None,
    min_free_space_gb: float = DEFAULT_MIN_FREE_SPACE_GB,
    prepare_host: bool = True,
) -> str:
    """
    Set up libvirt and prerequisites on the remote host.
    This is idempotent - safe to run multiple times.

    Args:
        host: Remote host address
        user: SSH user
        libvirt_pool_path: Explicit target directory for the libvirt default
            storage pool. If not provided (None), the location is chosen
            automatically: whichever real mount point has the most free
            space (falling back to the default /var/lib/libvirt/images on
            root if root itself has enough room or the most space overall).
        min_free_space_gb: Minimum free space (GB) required. Used both to
            decide whether root itself is good enough, and to decide
            whether an already-configured pool location still has enough
            room (avoiding unnecessary relocation on every run).

    Reference: https://kcli.readthedocs.io/en/latest/#prerequisites
    """
    print(f"Setting up remote host: {user}@{host}")

    # Check SSH connectivity
    ssh_success, ssh_error = check_ssh_connectivity(host, user)
    if not ssh_success:
        # Show the SSH command that was attempted for debugging
        ssh_opts = get_ssh_opts()
        error_details = (
            f"Cannot connect via SSH to {user}@{host}\n"
            f"SSH command: ssh {ssh_opts} {user}@{host}\n"
            f"Error: {ssh_error}\n\n"
            "Troubleshooting:\n"
            "1. Verify the SSH key has correct permissions (chmod 600)\n"
            "2. Verify the remote host is reachable (ping)\n"
            "3. Verify SSH key is authorized on the remote host\n"
            "4. Try manually: ssh {ssh_opts} {user}@{host} 'echo test'"
        )
        raise DeployError(error_details)
    print("  SSH connection verified.")

    if not prepare_host:
        print("  Validating existing libvirt setup without changing host services...")
        _validate_prepared_libvirt_host(
            host, user, min_free_space_gb, expected_pool_path=libvirt_pool_path
        )
        oc_path = ensure_remote_oc(host, user, prepare_host=False)
        print(f"Remote host {host} is ready (existing setup preserved).")
        return oc_path

    # Check if libvirt is installed
    result = ssh_cmd(host, user, "command -v virsh", check=False)
    if result.returncode != 0:
        print("  libvirt not found. Installing per kcli prerequisites...")

        # Detect package manager
        dnf_check = ssh_cmd(host, user, "command -v dnf", check=False)
        yum_check = ssh_cmd(host, user, "command -v yum", check=False)
        apt_check = ssh_cmd(host, user, "command -v apt-get", check=False)

        if dnf_check.returncode == 0:
            print("  Using dnf to install libvirt (RHEL/Fedora)...")
            ssh_cmd(host, user, "dnf -y install libvirt libvirt-daemon-driver-qemu qemu-kvm tar")
        elif yum_check.returncode == 0:
            print("  Using yum to install libvirt (CentOS/older RHEL)...")
            ssh_cmd(host, user, "yum -y install libvirt libvirt-daemon-driver-qemu qemu-kvm tar")
        elif apt_check.returncode == 0:
            print("  Using apt-get to install libvirt (Debian/Ubuntu)...")
            ssh_cmd(host, user, "apt-get update && apt-get install -y libvirt-daemon-system libvirt-clients qemu-kvm")
        else:
            raise DeployError("No supported package manager found on remote host (dnf/yum/apt-get)")

        # Enable libvirt before checking supplementary group membership.
        ssh_cmd(host, user, "systemctl enable --now libvirtd")
        print("  libvirt installed successfully.")
    else:
        print("  libvirt is already installed.")

    ensure_remote_libvirt_groups(host, user)

    # Fix the system.token permission issue
    print("  Fixing libvirt token permissions...")
    ssh_cmd(host, user, "rm -rf /run/libvirt/common && systemctl restart virtlogd libvirtd", check=False)

    # Enable modular libvirt daemons (required for newer kcli/libvirt versions)
    print("  Enabling modular libvirt daemons...")
    ssh_cmd(
        host, user,
        "for svc in virtqemud virtstoraged virtnetworkd virtnodedevd virtsecretd virtinterfaced virtnwfilterd; do "
        "systemctl enable --now ${svc}.socket 2>/dev/null || true; "
        "systemctl enable --now ${svc}-ro.socket 2>/dev/null || true; "
        "systemctl enable --now ${svc}-admin.socket 2>/dev/null || true; "
        "done",
        check=False
    )

    # Determine the storage pool's target directory and whether it needs
    # to be (re)defined.
    #
    # Deliberately simple by design (see MGMT-23421): we never move
    # existing volumes between locations. An earlier version of this
    # function did attempt that (to auto-recover when a pool's partition
    # filled up), but relocating files out from under libvirt turned out to
    # require also fixing qcow2 backing-file pointers and snapshot metadata
    # that live independently of the moved files -- real bugs that were
    # easy to introduce and easy to miss. The trade-off here is a hard
    # failure instead of automatic migration: if the pool already holds
    # volumes and there isn't enough room, we ask the operator to free up
    # space (or move things themselves) rather than risk silently
    # corrupting libvirt state.
    needs_define = False
    current_path: Optional[str] = None
    pool_is_empty = True

    pool_check = ssh_cmd(host, user, "virsh -c qemu:///system pool-info default", check=False)
    pool_exists = pool_check.returncode == 0

    if pool_exists:
        dumpxml = ssh_cmd(host, user, "virsh -c qemu:///system pool-dumpxml default", check=False)
        if dumpxml.returncode != 0:
            raise DeployError(
                f"Failed to inspect existing storage pool: {dumpxml.stderr}"
            )
        current_match = re.search(r"<path>(.*?)</path>", dumpxml.stdout)
        current_path = current_match.group(1).rstrip("/") if current_match else None

        if current_path:
            find_result = ssh_cmd(
                host, user,
                f"find {shlex.quote(current_path)} -mindepth 1 -maxdepth 1 2>/dev/null",
                check=False,
            )
            pool_is_empty = not any(line.strip() for line in find_result.stdout.splitlines())

    if libvirt_pool_path:
        desired_path = libvirt_pool_path.rstrip("/")
    elif not pool_exists or pool_is_empty:
        # Nothing to preserve, so it's safe to automatically pick whichever
        # mount currently has the most free space.
        desired_path = select_storage_mount(host, user, min_free_space_gb)
    elif (free_gb := _get_free_space_gb(host, user, current_path)) >= min_free_space_gb:
        print(f"  Current storage location {current_path} still has sufficient free space, keeping it.")
        desired_path = current_path
    else:
        raise DeployError(
            f"Storage pool at {current_path} only has {free_gb:.0f}GB free "
            f"(need {min_free_space_gb:.0f}GB) and already holds existing "
            "volumes. Automatic relocation between partitions is not "
            "supported -- free up space (e.g. `make cluster-delete` old "
            "clusters) or move the pool yourself, then re-run."
        )

    print(f"  Configuring default storage pool at {desired_path}...")

    if not pool_exists:
        needs_define = True
    elif current_path == desired_path:
        print("  Default storage pool already configured at correct path.")
    elif not pool_is_empty:
        # Only reachable via an explicit libvirt_pool_path override that
        # points somewhere other than a pool that already holds volumes.
        raise DeployError(
            f"Storage pool at {current_path} already holds existing volumes, "
            f"but a different location ({desired_path}) was requested. "
            "Automatic relocation between partitions is not supported -- "
            "manually move the pool or clear it, then re-run."
        )
    else:
        # The pool exists but is empty, so there's nothing on disk to
        # preserve -- just move the pool definition itself.
        print(f"  Storage pool points to {current_path or 'unknown path'} (empty), redefining at {desired_path}...")

        destroy_result = ssh_cmd(host, user, "virsh -c qemu:///system pool-destroy default", check=False)
        if destroy_result.returncode != 0 and "not active" not in destroy_result.stderr.lower():
            raise DeployError(f"Failed to stop existing storage pool: {destroy_result.stderr}")

        undefine_result = ssh_cmd(host, user, "virsh -c qemu:///system pool-undefine default", check=False)
        if undefine_result.returncode != 0:
            raise DeployError(f"Failed to undefine existing storage pool: {undefine_result.stderr}")

        needs_define = True

    quoted_desired_path = shlex.quote(desired_path)

    if needs_define:
        ssh_cmd(host, user, f"mkdir -p {quoted_desired_path}")
        define_result = ssh_cmd(
            host, user,
            f"virsh -c qemu:///system pool-define-as default dir --target {quoted_desired_path}",
            check=False
        )
        if define_result.returncode != 0:
            raise DeployError(f"Failed to define storage pool: {define_result.stderr}")
        print(f"  Default storage pool defined at {desired_path}.")

    # Ensure the pool directory carries the SELinux context libvirt/qemu expects.
    # Individual volumes get dynamically relabeled by libvirt when a VM starts, but
    # the directory itself (and any pre-existing files moved in above) may still
    # carry the wrong context (e.g. user_home_t under /home) otherwise. Run this
    # unconditionally so pre-existing pools with the wrong label also get fixed.
    semanage_check = ssh_cmd(host, user, "command -v semanage && command -v restorecon", check=False)
    if semanage_check.returncode == 0:
        # `semanage fcontext -m` only ever touches *local* customizations --
        # it can't "modify" a rule that comes from base policy. Paths like
        # /var/lib/libvirt/images are already virt_image_t out of the box
        # (no local override exists to add or modify), so unconditionally
        # trying "-a, falling back to -m" isn't reliable across all
        # semanage/policycoreutils versions. Check what context the path
        # would actually resolve to first, and only add a local override
        # when it's genuinely missing or wrong.
        matchpathcon_result = ssh_cmd(host, user, f"matchpathcon -n {quoted_desired_path}", check=False)
        context_parts = matchpathcon_result.stdout.strip().split(":")
        already_labeled = matchpathcon_result.returncode == 0 and "virt_image_t" in context_parts

        if not already_labeled:
            fcontext_pattern = shlex.quote(f"{desired_path}(/.*)?")
            fcontext_result = ssh_cmd(
                host, user,
                f"semanage fcontext -a -t virt_image_t {fcontext_pattern} 2>/dev/null || "
                f"semanage fcontext -m -t virt_image_t {fcontext_pattern}",
                check=False
            )
            if fcontext_result.returncode != 0:
                raise DeployError(
                    f"Failed to set SELinux fcontext for {desired_path}: {fcontext_result.stderr}"
                )

        restorecon_result = ssh_cmd(host, user, f"restorecon -R {quoted_desired_path}", check=False)
        if restorecon_result.returncode != 0:
            raise DeployError(
                f"Failed to apply SELinux context for {desired_path}: {restorecon_result.stderr}"
            )

        print(f"  SELinux context set to virt_image_t for {desired_path}.")
    else:
        print("  semanage/restorecon not found; skipping SELinux relabeling.")

    # Ensure pool is started and set to autostart
    start_result = ssh_cmd(host, user, "virsh -c qemu:///system pool-start default", check=False)
    if start_result.returncode != 0 and "already active" not in start_result.stderr.lower():
        raise DeployError(f"Failed to start storage pool: {start_result.stderr}")

    ssh_cmd(host, user, "virsh -c qemu:///system pool-autostart default", check=False)
    print("  Storage pool ready.")

    # Verify libvirt is working
    result = ssh_cmd(host, user, "virsh -c qemu:///system list --all", check=False)
    if result.returncode != 0:
        raise DeployError("libvirt is not working on the remote host after setup")

    # Install oc client and report the path used by the deploy workflow.
    print("  Ensuring oc client is installed...")
    oc_path = ensure_remote_oc(host, user, prepare_host=True)
    print(f"Remote host {host} setup complete!")
    return oc_path


def get_kcli_client_name(host: str) -> str:
    """Generate a kcli client name from the hostname."""
    # Use the first part of the hostname
    return host.split(".")[0]


def _create_ssh_config(host: str, user: str, key_path: str) -> None:
    """Create SSH config file entry for the given host."""
    ssh_dir = Path.home() / ".ssh"
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    ssh_config_file = ssh_dir / "config"

    # Build SSH config entry
    ssh_config_lines = [
        f"Host {host}",
        f"    User {user}",
        f"    IdentityFile {key_path}",
        f"    StrictHostKeyChecking no",
        f"    UserKnownHostsFile /dev/null",
        f"    LogLevel ERROR",
        f"    ConnectTimeout 30",
        f"    ServerAliveInterval 10",
        f"    ServerAliveCountMax 3",
        f"    BatchMode yes",
    ]

    ssh_config_content = "\n".join(ssh_config_lines) + "\n\n"

    # Remove existing entry for this host if present
    if ssh_config_file.exists():
        existing_config = ssh_config_file.read_text()
        pattern = rf"Host {re.escape(host)}\n(?:    .*\n)*\n?"
        existing_config = re.sub(pattern, "", existing_config)
        ssh_config_file.write_text(existing_config + ssh_config_content)
    else:
        ssh_config_file.write_text(ssh_config_content)

    ssh_config_file.chmod(0o600)
    print(f"  Created SSH config entry for {host}")


def _create_ssh_wrapper(key_path: str) -> None:
    """Load the configured private key into ssh-agent for kcli host access."""
    key_file = Path(key_path).expanduser()
    if not key_file.is_file():
        raise DeployError(f"Configured SSH private key not found: {key_file}")

    if not os.environ.get("SSH_AUTH_SOCK"):
        print("  Starting ssh-agent...")
        result = subprocess.run(["ssh-agent", "-s"], capture_output=True, text=True, check=False)
        if result.returncode != 0:
            raise DeployError(f"Could not start ssh-agent: {result.stderr.strip()}")
        for line in result.stdout.split("\n"):
            if "=" in line and not line.startswith("echo"):
                assignment = line.split(";")[0].strip()
                if "=" in assignment:
                    key, value = assignment.split("=", 1)
                    os.environ[key.strip()] = value.strip()
    else:
        print(f"  Using existing ssh-agent: {os.environ['SSH_AUTH_SOCK']}")

    result = subprocess.run(["ssh-add", str(key_file)], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise DeployError(f"Could not add configured SSH key to ssh-agent: {result.stderr.strip()}")
    print("  ✓ SSH key added to agent")
def configure_kcli_remote_client(host: str, user: str) -> str:
    """
    Configure kcli to connect to the remote host.
    Returns the kcli client name.

    Uses SSH agent to load the key, which kcli will definitely respect.
    """
    import yaml
    import os

    client_name = get_kcli_client_name(host)

    # Use HOME from environment (might be set to /tmp/ssh-home if real home not writable)
    home_dir = Path(os.environ.get("HOME", str(Path.home())))
    kcli_dir = home_dir / ".kcli"
    kcli_dir.mkdir(parents=True, exist_ok=True)
    config_file = kcli_dir / "config.yml"

    # Load existing config or create empty
    config = {}
    if config_file.exists():
        config = yaml.safe_load(config_file.read_text()) or {}

    # kcli requires a default section when multiple clients exist.
    default_section = config.get("default")
    if default_section is None:
        config["default"] = {"client": client_name}
    elif not isinstance(default_section, dict):
        raise DeployError("~/.kcli/config.yml 'default' section must be a mapping")
    else:
        default_section.setdefault("client", client_name)

    # Remove existing client entry if present
    config.pop(client_name, None)

    # Build the client config
    client_config = {
        "host": host,
        "user": user,
        "protocol": "ssh",
        "pool": "default",
        "type": "kvm",
    }

    # Add the new client
    # Force client_name to be a string in YAML (prevent "10" from becoming integer 10)
    config[str(client_name)] = client_config

    # Write config with explicit string quoting for keys that look like numbers
    yaml_content = yaml.dump(config, default_flow_style=False, allow_unicode=True)
    # Ensure numeric-looking keys are quoted
    if client_name.isdigit():
        yaml_content = yaml_content.replace(f"{client_name}:", f"'{client_name}':")
    config_file.write_text(yaml_content)
    print(f"kcli client '{client_name}' configured for {user}@{host}")

    # If SSH key is configured, create SSH wrapper and config
    if _ssh_mod.ssh_key_path:
        # Use absolute path but don't resolve symlinks (keep /var/run as-is, not /run)
        if Path(_ssh_mod.ssh_key_path).is_absolute():
            abs_key_path = _ssh_mod.ssh_key_path
        else:
            abs_key_path = str(Path(_ssh_mod.ssh_key_path).absolute())
        print(f"Configuring SSH wrapper for kcli to use key: {abs_key_path}")

        # Create SSH config (might help in some cases)
        _create_ssh_config(host, user, abs_key_path)

        # Create SSH wrapper script - kcli doesn't honor ~/.ssh/config
        # so we need to force the SSH options via a wrapper
        _create_ssh_wrapper(abs_key_path)

    # Verify kcli connection
    print(f"Verifying kcli connection to {host}...")
    result = run(["kcli", "-C", client_name, "list", "vm"], check=False, capture_output=True)
    if result.returncode != 0:
        error_msg = f"kcli cannot connect to remote host '{client_name}'.\n"
        if result.stderr:
            error_msg += f"Error: {result.stderr}\n"
        error_msg += f"\nDebug: Try manually:\n  ssh {host} 'echo test'\n  kcli -C {client_name} list vm"
        raise DeployError(error_msg)

    print(f"  ✓ kcli connection verified")
    return client_name


def setup_remote_cluster_access(
    host: str,
    user: str,
    cluster_name: str,
    api_ip: str,
    domain: str,
) -> str:
    """Copy cluster access files to the remote SSH user's private home directory."""
    auth_dir = Path.home() / ".kcli" / "clusters" / cluster_name / "auth"
    kubeconfig_path = auth_dir / "kubeconfig"
    password_file = auth_dir / "kubeadmin-password"

    timeout = 120
    start = time.time()
    while not kubeconfig_path.exists():
        if time.time() - start > timeout:
            raise DeployError(f"Timeout waiting for kubeconfig at {kubeconfig_path}")
        print(f"  Waiting for kubeconfig... ({int(time.time() - start)}s)")
        time.sleep(5)

    if user == "root":
        remote_kubeconfig = "/root/kubeconfig"
    else:
        remote_home = get_remote_home(host, user)
        remote_kubeconfig = f"{remote_home}/.kube/intel-ci/kubeconfig"
        remote_auth_dir = str(Path(remote_kubeconfig).parent)
        ssh_cmd(
            host, user,
            f"mkdir -p {shlex.quote(remote_auth_dir)} && chmod 700 {shlex.quote(remote_auth_dir)}",
            as_user=True,
        )

    scp_cmd(str(kubeconfig_path), f"{user}@{host}:{remote_kubeconfig}")
    ssh_cmd(
        host, user, f"chmod 600 {shlex.quote(remote_kubeconfig)}", as_user=True
    )

    remote_password_file = str(Path(remote_kubeconfig).parent / "kubeadmin-password")
    if password_file.is_file():
        scp_cmd(str(password_file), f"{user}@{host}:{remote_password_file}")
        ssh_cmd(
            host, user, f"chmod 600 {shlex.quote(remote_password_file)}", as_user=True
        )
        print(f"  Kubeadmin password file copied to {remote_password_file} on {host} (mode 600).")
    else:
        print("  Kubeadmin password file was not produced; no remote copy was made.")

    api_hostname = f"api.{cluster_name}.{domain}"
    hosts_line = f"{api_ip} {api_hostname}"
    ssh_cmd(
        host, user,
        f"grep -Fq -- {shlex.quote(api_hostname)} /etc/hosts || "
        f"printf '%s\n' {shlex.quote(hosts_line)} >> /etc/hosts",
        check=False,
    )
    print(f"  Remote host configured for cluster access ({remote_kubeconfig}).")
    return remote_kubeconfig


def cleanup_remote_cluster_access(
    host: str,
    user: str,
    cluster_name: str,
    *,
    ssh_key: Optional[str] = None,
    cleanup_ssh_key: bool = False,
) -> None:
    """Remove a deleted cluster's remote access files and optional CI key copy."""
    if ssh_key:
        set_ssh_key_path(ssh_key)

    if user == "root":
        remote_home = "/root"
        remote_kubeconfig = "/root/kubeconfig"
    else:
        remote_home = get_remote_home(host, user)
        remote_kubeconfig = f"{remote_home}/.kube/intel-ci/kubeconfig"
    remote_password_file = str(Path(remote_kubeconfig).parent / "kubeadmin-password")

    result = ssh_cmd(
        host,
        user,
        f"rm -f {shlex.quote(remote_kubeconfig)} {shlex.quote(remote_password_file)}",
        check=False,
        as_user=True,
    )
    if result.returncode != 0:
        raise DeployError(
            f"Could not remove the remote kubeconfig for cluster {cluster_name}: "
            f"{result.stderr or result.stdout}"
        )

    if not cleanup_ssh_key or not ssh_key:
        return

    local_key = Path(ssh_key).expanduser()
    if not local_key.is_file():
        raise DeployError(f"SSH key needed for remote cleanup is missing: {local_key}")
    remote_key = f"{remote_home}/.ssh/{local_key.name}"
    exists = ssh_cmd(
        host,
        user,
        f"test -f {shlex.quote(remote_key)}",
        check=False,
        as_user=True,
    )
    if exists.returncode != 0:
        return

    local_digest = hashlib.sha256(local_key.read_bytes()).hexdigest()
    remote_result = ssh_cmd(
        host,
        user,
        f"sha256sum {shlex.quote(remote_key)}",
        check=False,
        as_user=True,
    )
    remote_fields = remote_result.stdout.split()
    if remote_result.returncode != 0 or not remote_fields or remote_fields[0] != local_digest:
        raise DeployError(
            f"Remote SSH key at {remote_key} does not match this job's key; left it untouched."
        )

    result = ssh_cmd(
        host,
        user,
        f"rm -f {shlex.quote(remote_key)} {shlex.quote(remote_key + '.pub')}",
        check=False,
        as_user=True,
    )
    if result.returncode != 0:
        raise DeployError(
            f"Could not remove the temporary remote SSH key at {remote_key}: "
            f"{result.stderr or result.stdout}"
        )


def wait_for_cluster_ready(
    host: str,
    user: str,
    api_ip: str,
    timeout: int = 3600,
    kubeconfig_path: str = "/root/kubeconfig",
    oc_path: str = "oc",
) -> bool:
    """
    Wait for the cluster to be ready by checking via the remote host.
    Returns True if cluster is ready, raises DeployError on timeout.
    """
    print(f"Waiting for cluster to be ready (timeout: {timeout}s)...")

    start_time = time.time()
    api_ready = False

    while True:
        elapsed = int(time.time() - start_time)

        if elapsed >= timeout:
            raise DeployError(f"Timeout waiting for cluster to be ready after {timeout}s")

        # Check if API is responding
        if not api_ready:
            result = ssh_cmd(host, user, f"curl -sk https://{api_ip}:6443/version", check=False)
            if "gitVersion" in result.stdout:
                print(f"  Kubernetes API is responding! ({elapsed}s)")
                api_ready = True
            else:
                print(f"  Waiting for Kubernetes API... ({elapsed}s)")
                time.sleep(30)
                continue

        # Check cluster version status using oc get with simple output parsing
        # Complex jsonpath doesn't work well over SSH, so we parse the table output
        cv_result = ssh_cmd(
            host, user,
            f"export KUBECONFIG={shlex.quote(kubeconfig_path)}; "
            f"{shlex.quote(oc_path)} get clusterversion version --no-headers 2>/dev/null || echo ''",
            check=False
        ).stdout.strip()

        # Parse: NAME VERSION AVAILABLE PROGRESSING SINCE STATUS
        # Example: version 4.20.6 True False 10m Cluster version is 4.20.6
        cv_available = ""
        cv_progressing = ""
        if cv_result:
            parts = cv_result.split()
            if len(parts) >= 4:
                cv_available = parts[2]    # AVAILABLE column
                cv_progressing = parts[3]  # PROGRESSING column

        if cv_available == "True" and cv_progressing == "False":
            print(f"\n{'='*50}")
            print("SUCCESS! Cluster is ready!")
            print(f"{'='*50}")
            return True

        # Show current status
        node_status = ssh_cmd(
            host, user,
            f"export KUBECONFIG={shlex.quote(kubeconfig_path)}; "
            f"{shlex.quote(oc_path)} get nodes --no-headers 2>/dev/null | head -1",
            check=False
        ).stdout.strip()

        print(f"  Cluster status: Available={cv_available or 'Unknown'}, Progressing={cv_progressing or 'Unknown'} ({elapsed}s)")
        if node_status:
            print(f"  Node: {node_status}")

        time.sleep(30)


def get_cluster_status(
    host: str, user: str, kubeconfig_path: str = "/root/kubeconfig", oc_path: str = "oc"
) -> str:
    """Get the current cluster status from the remote host."""
    result = ssh_cmd(
        host, user,
        f"export KUBECONFIG={shlex.quote(kubeconfig_path)}; "
        f"{shlex.quote(oc_path)} get clusterversion 2>/dev/null; echo ''; "
        f"{shlex.quote(oc_path)} get nodes 2>/dev/null; echo ''; "
        f"{shlex.quote(oc_path)} get co 2>/dev/null | head -20",
        check=False
    )
    return result.stdout


def print_access_instructions(
    host: str,
    user: str,
    cluster_name: str,
    api_ip: str,
    domain: str,
    kcli_client: str,
    remote_kubeconfig: str = "/root/kubeconfig",
    oc_path: str = "oc",
) -> None:
    """Print instructions for accessing the cluster."""
    kubeconfig_path = Path.home() / ".kcli" / "clusters" / cluster_name / "auth"
    password_file = kubeconfig_path / "kubeadmin-password"
    remote_password_file = Path(remote_kubeconfig).parent / "kubeadmin-password"
    if password_file.is_file():
        password_instructions = (
            f"Kubeadmin password file (contents not printed): {remote_password_file} on {host}\n"
            f"  Retrieve for manual debugging: ssh {user}@{host} 'cat {remote_password_file}'"
        )
    else:
        password_instructions = "Kubeadmin password file was not produced."

    print(f"""
{'='*60}
ACCESS INSTRUCTIONS
{'='*60}

Kubeconfig (local): {kubeconfig_path / 'kubeconfig'}
Kubeconfig (remote): {remote_kubeconfig} on {host}
{password_instructions}

To run oc commands via remote host:
  ssh {user}@{host} 'export KUBECONFIG={remote_kubeconfig}; {oc_path} get nodes'

To access from your local machine, set up an SSH tunnel:
  ssh -L 6443:{api_ip}:6443 -L 443:{api_ip}:443 {user}@{host} -N &
  echo '127.0.0.1 api.{cluster_name}.{domain}' | sudo tee -a /etc/hosts
  export KUBECONFIG={kubeconfig_path / 'kubeconfig'}
  oc get nodes

{'='*60}
To delete the cluster:
  kcli -C {kcli_client} delete cluster {cluster_name} -y
{'='*60}
""")


from vm import attach_pci_devices  # noqa: F401 — re-export for backward compatibility
