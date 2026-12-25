.PHONY: tf-bootstrap tf-init tf-plan tf-apply tf-validate install up down logs migrate seed test test-unit lint fmt typecheck load chaos destroy
COMPOSE = docker compose --env-file .env -f infra/docker-compose.yml

install:            ## create .venv with dev dependencies
	python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'

.env:               ## a fresh random Fernet key per machine, kept out of git
	python3 scripts/gen_env.py

up: .env            ## start Postgres, Kafka, Redis, Prometheus, Grafana; migrate and seed
	$(COMPOSE) up -d --build --wait postgres redis kafka kafka-topics prometheus grafana
	$(COMPOSE) run --rm migrate
	$(COMPOSE) run --rm seed

down:
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f

migrate: .env
	$(COMPOSE) run --rm migrate

seed: .env
	$(COMPOSE) run --rm seed

test:               ## unit + integration (integration uses Testcontainers: needs Docker)
	.venv/bin/pytest

test-unit:
	.venv/bin/pytest tests/unit

lint:
	.venv/bin/ruff check . && .venv/bin/ruff format --check .

fmt:
	.venv/bin/ruff check . --fix && .venv/bin/ruff format .

typecheck:
	.venv/bin/mypy libs services tests scripts migrations/env.py

load:               ## k6 load tests (added by the proof thread)
	@echo "load tests arrive with the proof thread (load/)"; exit 1

chaos:              ## kill-the-service tests (added by the proof thread)
	@echo "chaos tests arrive with the proof thread (tests/chaos/)"; exit 1

TF = terraform -chdir=infra/terraform

tf-validate:        ## offline check of the Terraform code; needs no AWS account
	terraform fmt -check -recursive infra/terraform
	cd infra/terraform && terraform init -backend=false -input=false && terraform validate
	cd infra/terraform/bootstrap && terraform init -backend=false -input=false && terraform validate

tf-bootstrap:       ## ONCE: create the state bucket + lock table (uses your AWS login)
	cd infra/terraform/bootstrap && terraform init && terraform apply
	cd infra/terraform/bootstrap && terraform output -raw backend_config > ../backend.hcl

tf-init:
	$(TF) init -backend-config=backend.hcl

tf-plan: tf-init    ## shows what would be created; changes nothing
	$(TF) plan

tf-apply: tf-init   ## creates the AWS environment (asks for confirmation); costs money
	$(TF) apply

destroy:            ## removes everything except the state bucket and lock table
	$(TF) init -backend-config=backend.hcl
	$(TF) destroy
