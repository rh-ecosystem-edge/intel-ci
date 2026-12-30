"""Vendor-neutral configuration for the OpenShift cluster provisioner."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

VERSION_CHANNEL = "stable"
DEFAULT_MIN_FREE_SPACE_GB = 100


@dataclass
class RemoteConfig:
    """Optional remote libvirt host configuration."""

    host: str | None = None
    user: str = "root"
    ssh_key_path: str | None = None
    sudo: bool = False
    prepare_host: bool = True
    cleanup_ssh_key: bool = False
    libvirt_pool_path: str | None = None
    min_free_space_gb: float = DEFAULT_MIN_FREE_SPACE_GB


@dataclass
class NodeConfig:
    numcpus: int
    memory: int


@dataclass
class ClusterConfig:
    """Cluster inputs consumed by kcli and the generic lifecycle helpers."""

    ocp_version: str
    pull_secret_path: str
    cluster_name: str
    domain: str
    ctlplanes: int
    workers: int
    ctlplane: NodeConfig
    worker: NodeConfig
    disk_size: int
    network: str
    api_ip: str
    remote: RemoteConfig
    pci_devices: list[str]
    wait_timeout: int
    version_channel: str = VERSION_CHANNEL


def _expand_path(value: str | None) -> str | None:
    if value is None:
        return None
    return os.path.expanduser(os.path.expandvars(value))


def _required(mapping: dict[str, Any], key: str) -> Any:
    try:
        return mapping[key]
    except KeyError as exc:
        raise ValueError(f"Missing required config key: {key}") from exc


def _positive_int(value: Any, name: str, *, allow_zero: bool = False) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer, got {value!r}") from None
    minimum = 0 if allow_zero else 1
    if parsed < minimum:
        qualifier = "non-negative" if allow_zero else "positive"
        raise ValueError(f"{name} must be {qualifier}, got {parsed}")
    return parsed


def _parse_bool(value: Any, name: str, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be true or false")
    return value


def _parse_min_free_space_gb(value: Any) -> float:
    if value is None:
        return float(DEFAULT_MIN_FREE_SPACE_GB)
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"remote.min_free_space_gb must be a number, got {value!r}") from None
    if not math.isfinite(parsed) or parsed < 0:
        raise ValueError("remote.min_free_space_gb must be finite and non-negative")
    return parsed


def _parse_node(raw: dict[str, Any], name: str) -> NodeConfig:
    return NodeConfig(
        numcpus=_positive_int(_required(raw, "numcpus"), f"{name}.numcpus"),
        memory=_positive_int(_required(raw, "memory"), f"{name}.memory"),
    )


def parse_config(raw: dict[str, Any]) -> ClusterConfig:
    """Parse and validate the generic cluster configuration."""
    if not isinstance(raw, dict):
        raise ValueError("Cluster configuration must be a YAML mapping")

    remote_data = raw.get("remote") or {}
    if not isinstance(remote_data, dict):
        raise ValueError("remote must be a YAML mapping")
    host = remote_data.get("host") or None
    raw_ssh_key = remote_data.get("ssh_key_path")
    ssh_key_path = _expand_path(raw_ssh_key)
    if raw_ssh_key and not ssh_key_path:
        raise ValueError(
            "remote.ssh_key_path resolved to an empty path; export SSH_KEY_PATH "
            "or provide a concrete path."
        )
    remote = RemoteConfig(
        host=str(host) if host else None,
        user=str(remote_data.get("user", "root")),
        ssh_key_path=ssh_key_path,
        sudo=_parse_bool(remote_data.get("sudo"), "remote.sudo", False),
        prepare_host=_parse_bool(remote_data.get("prepare_host"), "remote.prepare_host", True),
        cleanup_ssh_key=_parse_bool(
            remote_data.get("cleanup_ssh_key"), "remote.cleanup_ssh_key", False
        ),
        libvirt_pool_path=remote_data.get("libvirt_pool_path") or None,
        min_free_space_gb=_parse_min_free_space_gb(remote_data.get("min_free_space_gb")),
    )

    pci_devices = raw.get("pci_devices") or []
    if isinstance(pci_devices, str):
        pci_devices = [part.strip() for part in pci_devices.replace(",", " ").split() if part.strip()]
    if not isinstance(pci_devices, list) or not all(isinstance(item, str) for item in pci_devices):
        raise ValueError("pci_devices must be a list of PCI addresses or a comma-separated string")

    version = str(_required(raw, "ocp_version")).strip()
    if not version:
        raise ValueError("ocp_version must not be empty")

    raw_pull_secret = _required(raw, "pull_secret_path")
    pull_secret = _expand_path(str(raw_pull_secret)) if raw_pull_secret else None
    if not pull_secret:
        raise ValueError("pull_secret_path must not be empty")

    return ClusterConfig(
        ocp_version=version,
        pull_secret_path=pull_secret,
        cluster_name=str(_required(raw, "cluster_name")),
        domain=str(_required(raw, "domain")),
        ctlplanes=_positive_int(_required(raw, "ctlplanes"), "ctlplanes"),
        workers=_positive_int(_required(raw, "workers"), "workers", allow_zero=True),
        ctlplane=_parse_node(_required(raw, "ctlplane"), "ctlplane"),
        worker=_parse_node(_required(raw, "worker"), "worker"),
        disk_size=_positive_int(_required(raw, "disk_size"), "disk_size"),
        network=str(_required(raw, "network")),
        api_ip=str(_required(raw, "api_ip")),
        remote=remote,
        pci_devices=pci_devices,
        wait_timeout=_positive_int(_required(raw, "wait_timeout"), "wait_timeout"),
        version_channel=str(raw.get("version_channel", VERSION_CHANNEL)),
    )


def load_config_file(config_path: str | Path) -> dict[str, Any]:
    path = Path(config_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {path}")
    with path.open(encoding="utf-8") as stream:
        data = yaml.safe_load(stream)
    if data is None:
        raise ValueError(f"Configuration file is empty: {path}")
    if not isinstance(data, dict):
        raise ValueError(f"Configuration must be a YAML mapping: {path}")
    return data


def load_cluster_config(config_path: str | Path) -> ClusterConfig:
    return parse_config(load_config_file(config_path))


def get_kcli_params(config: ClusterConfig, tag: str) -> dict[str, Any]:
    """Translate the generic config into kcli's OpenShift parameters."""
    return {
        "cluster": config.cluster_name,
        "domain": config.domain,
        "network": config.network,
        "ctlplanes": config.ctlplanes,
        "workers": config.workers,
        "ctlplane_memory": config.ctlplane.memory,
        "ctlplane_numcpus": config.ctlplane.numcpus,
        "worker_memory": config.worker.memory,
        "worker_numcpus": config.worker.numcpus,
        "disk_size": config.disk_size,
        "tag": tag,
        "pull_secret": config.pull_secret_path,
        "api_ip": config.api_ip,
        "version": config.version_channel,
    }


def get_cluster_topology_description(ctlplanes: int, workers: int) -> str:
    if ctlplanes == 1 and workers == 0:
        return "SNO (Single Node OpenShift)"
    return f"{ctlplanes} control plane(s) + {workers} worker(s)"


def print_config(params: dict[str, Any]) -> None:
    topology = get_cluster_topology_description(params["ctlplanes"], params["workers"])
    print("=" * 60)
    print(f"OpenShift Cluster Configuration [{topology}]")
    print("=" * 60)
    for key, value in params.items():
        print(f"  {key}: {value}")
    print("=" * 60)
