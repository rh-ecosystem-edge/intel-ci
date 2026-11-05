.DEFAULT_GOAL := help

.PHONY: test cluster-deploy cluster-stop cluster-delete help
# Enable these when Intel GPU/operator flows are implemented:
# .PHONY: test-gpu cluster-operators cluster-cleanup must-gather

# Run Intel CI tests (currently the placeholder test)
test:
	./test-dummy.sh

# Future Python unit-test target, adapted from AMD CI once Intel test modules exist:
# test:
#	@status=0; \
#	PYTHONPATH=. python3 -m unittest discover -s tests/common -v || status=1; \
#	PYTHONPATH=. python3 -m unittest discover -s tests/gpu_operator_versions -v || status=1; \
#	exit $$status

# Future GPU verification target. Add the Intel test path and CLI command when implemented.
# For local clusters, use the local KUBECONFIG; for remote clusters, pass CONFIG_FILE_PATH.
# test-gpu:
# ifdef CONFIG_FILE_PATH
#	python3 cluster-provision/main.py --config $(CONFIG_FILE_PATH) test-gpu
# else
#	PYTHONPATH=. python3 -m pytest tests/intel_gpu/ -v
# endif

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

# Future Intel operator targets. Keep disabled until matching CLI handlers exist.
# cluster-operators:
# ifndef CONFIG_FILE_PATH
#	$(error CONFIG_FILE_PATH is required. Usage: make cluster-operators CONFIG_FILE_PATH=cluster-config.yaml)
# endif
#	python3 cluster-provision/main.py --config $(CONFIG_FILE_PATH) operators

# cluster-cleanup:
# ifndef CONFIG_FILE_PATH
#	$(error CONFIG_FILE_PATH is required. Usage: make cluster-cleanup CONFIG_FILE_PATH=cluster-config.yaml)
# endif
#	python3 cluster-provision/main.py --config $(CONFIG_FILE_PATH) cleanup

# must-gather:
# ifndef CONFIG_FILE_PATH
#	$(error CONFIG_FILE_PATH is required. Usage: make must-gather CONFIG_FILE_PATH=cluster-config.yaml)
# endif
#	python3 cluster-provision/main.py --config $(CONFIG_FILE_PATH) must-gather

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
	@echo "  make help                                      Show this help"
