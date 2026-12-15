# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Targets of the local lab. Run them as `make -C hacking <target>` from the repository root
# (or `cd hacking && make <target>`). The recommender's own checks (tests, lint) are not here:
# they run through pre-commit, see CONTRIBUTING.md.
#
# Every kubectl call goes through kctl.sh (repo-local kubeconfig, kind-vpa-lab only).
ifeq ($(wildcard kctl.sh),)
$(error run this from the hacking/ directory: make -C hacking <target>)
endif

KCTL    := ./kctl.sh
KUBECFG := $(CURDIR)/.kubeconfig

.PHONY: help cluster-up cluster-down infra-up app-build app-deploy recommender-build \
        recommender-deploy e2e lab-tune lab-untune

help: ## List targets
	@grep -E '^[a-z0-9-]+:.*##' $(MAKEFILE_LIST) | sed 's/:.*##/ -/'

cluster-up: ## Create the kind cluster vpa-lab (idempotent)
	cluster/up.sh

cluster-down: ## Delete the kind cluster vpa-lab
	cluster/down.sh

infra-up: ## Install metrics-server, kube-state-metrics, Prometheus and the VPA
	cluster/infra-up.sh

app-build: ## Build the demo app image and load it into kind
	docker build -t jvm-vpa-demo-app:dev app/
	KUBECONFIG=$(KUBECFG) kind load docker-image jvm-vpa-demo-app:dev --name vpa-lab

app-deploy: ## Deploy the demo app, its Services, PDB and VPA
	$(KCTL) apply -f lab/namespace.yaml
	$(KCTL) apply -f lab/demo-app.yaml
	$(KCTL) -n demo rollout status deploy/demo-app --timeout=180s

recommender-build: ## Build the recommender image and load it into kind
	docker build -t jvm-vpa-recommender:dev ../recommender/
	KUBECONFIG=$(KUBECFG) kind load docker-image jvm-vpa-recommender:dev --name vpa-lab

recommender-deploy: ## Deploy the recommender (kustomize; config.example.yaml is documentation, not a manifest)
	$(KCTL) apply -k ../deploy/recommender
	$(KCTL) -n jvm-vpa-recommender rollout status deploy/jvm-vpa-recommender --timeout=120s

e2e: ## Run the end-to-end scenarios S1-S9 (needs `make lab-tune`; ~3 h, see e2e/README.md; ARGS="S1 S3" selects)
	e2e/run_all.sh $(ARGS)

lab-tune: ## Apply the lab-speed profile: fast recommender config + VPA updater flags (lab only)
	$(KCTL) apply -f lab/recommender-config.lab.yaml
	lab/updater-tune.sh apply
	$(KCTL) -n jvm-vpa-recommender rollout restart deploy/jvm-vpa-recommender
	$(KCTL) -n jvm-vpa-recommender rollout status deploy/jvm-vpa-recommender --timeout=120s

lab-untune: ## Restore the production recommender config and the stock VPA updater flags
	$(KCTL) apply -f ../deploy/recommender/configmap.yaml
	lab/updater-tune.sh restore
	$(KCTL) -n jvm-vpa-recommender rollout restart deploy/jvm-vpa-recommender
	$(KCTL) -n jvm-vpa-recommender rollout status deploy/jvm-vpa-recommender --timeout=120s
