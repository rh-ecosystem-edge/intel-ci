.DEFAULT_GOAL := help

.PHONY: test cluster-deploy cluster-stop cluster-delete cluster-operators test-gpu must-gather help

# Run Intel CI tests (currently the placeholder test)
test:
	./test-dummy.sh

# ============================================
# OpenShift Cluster Provisioner
# ============================================
#
# Cluster configuration is provided via a YAML config file.
# Start from cluster-config.yaml.example and fill in machine/network details.

# Path to YAML configuration file (required for cluster targets)
CONFIG_FILE_PATH ?=

# ============================================
# OpenShift Cluster Management Targets
# ============================================

# Deploy an OpenShift cluster
# Usage: make cluster-deploy CONFIG_FILE_PATH=cluster-config.yaml
cluster-deploy:
ifndef CONFIG_FILE_PATH
	$(error CONFIG_FILE_PATH is required. Usage: make cluster-deploy CONFIG_FILE_PATH=cluster-config.yaml)
endif
	python3 cluster-provision/main.py --config $(CONFIG_FILE_PATH) deploy

# Stop remote OpenShift cluster VMs while preserving their disks
# Usage: make cluster-stop CONFIG_FILE_PATH=cluster-config.yaml
cluster-stop:
ifndef CONFIG_FILE_PATH
	$(error CONFIG_FILE_PATH is required. Usage: make cluster-stop CONFIG_FILE_PATH=cluster-config.yaml)
endif
	python3 cluster-provision/main.py --config $(CONFIG_FILE_PATH) stop

# Delete the OpenShift cluster
# Usage: make cluster-delete CONFIG_FILE_PATH=cluster-config.yaml
cluster-delete:
ifndef CONFIG_FILE_PATH
	$(error CONFIG_FILE_PATH is required. Usage: make cluster-delete CONFIG_FILE_PATH=cluster-config.yaml)
endif
	python3 cluster-provision/main.py --config $(CONFIG_FILE_PATH) delete

# Install cert-manager and Intel GPU DRA components before every GPU e2e run.
cluster-operators:
	bash e2e/install-gpu-operator.sh

# Run the GPU workload and expected no-claim control. The workload validates GPU access.
test-gpu:
	bash e2e/test-gpu-dra.sh

# Save cluster, operator, event, and workload diagnostics. Set MUST_GATHER=1 to add must-gather.
must-gather:
ifeq ($(MUST_GATHER),1)
	bash ci/collect-diagnostics.sh --must-gather
else
	bash ci/collect-diagnostics.sh
endif

help:
	@echo "Intel CI Cluster Provisioner"
	@echo ""
	@echo "Copy cluster-config.yaml.example to cluster-config.yaml and fill in environment-specific values."
	@echo ""
	@echo "Targets:"
	@echo "  make test                                      Run the current placeholder test"
	@echo "  make cluster-deploy CONFIG_FILE_PATH=<path>   Deploy the cluster"
	@echo "  make cluster-stop CONFIG_FILE_PATH=<path>     Stop remote cluster VMs and preserve disks"
	@echo "  make cluster-delete CONFIG_FILE_PATH=<path>   Delete the cluster"
	@echo "  make cluster-operators                        Install cert-manager and Intel GPU DRA components"
	@echo "  make test-gpu                                 Run GPU workload and no-claim checks"
	@echo "  make must-gather [MUST_GATHER=1]              Save diagnostics (optionally OpenShift must-gather)"
	@echo "  make help                                      Show this help"
