#!/usr/bin/env python3
"""Manage the generic OpenShift cluster lifecycle with kcli."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from common import DeployError
from config import ClusterConfig, get_kcli_params, load_cluster_config, print_config
from delete import delete_cluster
from deploy import deploy_cluster
from params import update_version_to_latest_patch
from shared.ssh import set_remote_sudo


def _write_artifact(name: str, value: str) -> None:
    artifact_dir = os.environ.get("ARTIFACT_DIR")
    if not artifact_dir:
        return
    path = Path(artifact_dir)
    path.mkdir(parents=True, exist_ok=True)
    (path / name).write_text(value + "\n", encoding="utf-8")
    print(f"Wrote {path / name}")


def cmd_deploy(config: ClusterConfig, config_file: str) -> int:
    """Provision a cluster and wait for the remote API to become ready."""
    version = update_version_to_latest_patch(config.ocp_version, config.version_channel)
    params = get_kcli_params(config, version)
    print_config(params)
    print(f"Remote host: {config.remote.host or 'local kcli host'}")
    print(f"Config file: {config_file}")
    if config.pci_devices:
        print(f"PCI passthrough devices: {config.pci_devices}")

    actual_version = deploy_cluster(
        params=params,
        remote_host=config.remote.host,
        remote_user=config.remote.user,
        wait_timeout=config.wait_timeout,
        ssh_key=config.remote.ssh_key_path,
        pci_devices=config.pci_devices,
        libvirt_pool_path=config.remote.libvirt_pool_path,
        min_free_space_gb=config.remote.min_free_space_gb,
        prepare_host=config.remote.prepare_host,
    )
    if actual_version and actual_version != version:
        print(
            f"Error: requested OpenShift {version}, but the cluster reports {actual_version}.",
            file=sys.stderr,
        )
        return 1

    _write_artifact("ocp.version", version)
    return 0


def cmd_delete(config: ClusterConfig) -> int:
    """Delete the configured cluster and its kcli artifacts."""
    delete_cluster(
        params={"cluster": config.cluster_name},
        remote_host=config.remote.host,
        remote_user=config.remote.user,
        ssh_key=config.remote.ssh_key_path,
        cleanup_ssh_key=config.remote.cleanup_ssh_key,
    )
    return 0


def cmd_stop(config: ClusterConfig) -> int:
    """Power off remote cluster VMs while preserving their disks."""
    if not config.remote.host:
        raise DeployError("The stop command is currently supported for remote hosts only")
    if config.remote.ssh_key_path:
        from shared.ssh import set_ssh_key_path
        set_ssh_key_path(config.remote.ssh_key_path)

    from vm import destroy_vm, shutdown_vm, vm_exists

    for role, count in (("ctlplane", config.ctlplanes), ("worker", config.workers)):
        for index in range(count):
            name = f"{config.cluster_name}-{role}-{index}"
            if vm_exists(config.remote.host, config.remote.user, name):
                shutdown_vm(config.remote.host, config.remote.user, name)
                print(f"Stopped {name}")
    bootstrap = f"{config.cluster_name}-bootstrap"
    if vm_exists(config.remote.host, config.remote.user, bootstrap):
        destroy_vm(config.remote.host, config.remote.user, bootstrap)
        print(f"Stopped {bootstrap}")
    return 0


COMMANDS = {"deploy": cmd_deploy, "delete": cmd_delete, "stop": cmd_stop}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Provision, stop, or delete an OpenShift cluster with kcli."
    )
    parser.add_argument(
        "-c", "--config", dest="config_file", required=True,
        help="Path to the generic cluster YAML configuration.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("deploy", help="Provision the cluster and wait for readiness")
    subparsers.add_parser("stop", help="Stop remote cluster VMs and preserve disks")
    subparsers.add_parser("delete", help="Delete the cluster")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = load_cluster_config(args.config_file)
        set_remote_sudo(config.remote.sudo)
        handler = COMMANDS[args.command]
        if args.command == "deploy":
            return handler(config, args.config_file)
        return handler(config)
    except (DeployError, FileNotFoundError, KeyError, RuntimeError, ValueError, yaml.YAMLError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
