# SPDX-License-Identifier: AGPL-3.0-or-later
# Every kubectl call goes through hacking/kctl.sh (repo-local kubeconfig, kind-vpa-lab only).
KCTL    := hacking/kctl.sh
VENV    := recommender/.venv/bin
KUBECFG := $(CURDIR)/hacking/.kubeconfig

.PHONY: help cluster-up cluster-down infra-up app-build app-deploy recommender-build \
        recommender-deploy test lint e2e lab-tune lab-untune

help: ## List targets
	@grep -E '^[a-z0-9-]+:.*##' $(MAKEFILE_LIST) | sed 's/:.*##/ -/'

cluster-up: ## Create the kind cluster vpa-lab (idempotent)
	hacking/cluster/up.sh

cluster-down: ## Delete the kind cluster vpa-lab
	hacking/cluster/down.sh

infra-up: ## Install metrics-server, kube-state-metrics, Prometheus and the VPA
	hacking/cluster/infra-up.sh

app-build: ## Build the demo app image and load it into kind
	docker build -t jvm-vpa-demo-app:dev hacking/app/
	KUBECONFIG=$(KUBECFG) kind load docker-image jvm-vpa-demo-app:dev --name vpa-lab

app-deploy: ## Deploy the demo app, its Services, PDB and VPA
	$(KCTL) apply -f hacking/lab/namespace.yaml
	$(KCTL) apply -f hacking/lab/demo-app.yaml
	$(KCTL) -n demo rollout status deploy/demo-app --timeout=180s

recommender-build: ## Build the recommender image and load it into kind
	docker build -t jvm-vpa-recommender:dev recommender/
	KUBECONFIG=$(KUBECFG) kind load docker-image jvm-vpa-recommender:dev --name vpa-lab

recommender-deploy: ## Deploy the recommender (namespace first; config.example.yaml is documentation, not a manifest)
	$(KCTL) apply -f deploy/recommender/namespace.yaml
	$(KCTL) apply -f deploy/recommender/serviceaccount.yaml -f deploy/recommender/rbac.yaml \
		-f deploy/recommender/configmap.yaml -f deploy/recommender/service.yaml \
		-f deploy/recommender/deployment.yaml
	$(KCTL) -n jvm-vpa-recommender rollout status deploy/jvm-vpa-recommender --timeout=120s

test: ## Run the recommender unit tests
	cd recommender && .venv/bin/pytest

lint: ## Lint the recommender with ruff
	cd recommender && .venv/bin/ruff check

e2e: ## Run the end-to-end scenarios S1-S9 (needs `make lab-tune`; ~3 h, see docs/E2E.md; ARGS="S1 S3" selects)
	hacking/e2e/run_all.sh $(ARGS)

lab-tune: ## Apply the lab-speed profile: fast recommender config + VPA updater flags (lab only)
	$(KCTL) apply -f hacking/lab/recommender-config.lab.yaml
	hacking/lab/updater-tune.sh apply
	$(KCTL) -n jvm-vpa-recommender rollout restart deploy/jvm-vpa-recommender
	$(KCTL) -n jvm-vpa-recommender rollout status deploy/jvm-vpa-recommender --timeout=120s

lab-untune: ## Restore the production recommender config and the stock VPA updater flags
	$(KCTL) apply -f deploy/recommender/configmap.yaml
	hacking/lab/updater-tune.sh restore
	$(KCTL) -n jvm-vpa-recommender rollout restart deploy/jvm-vpa-recommender
	$(KCTL) -n jvm-vpa-recommender rollout status deploy/jvm-vpa-recommender --timeout=120s
