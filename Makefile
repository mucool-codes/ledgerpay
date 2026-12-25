.PHONY: tf-bootstrap tf-init tf-plan tf-apply tf-validate install up down logs migrate seed test test-unit lint fmt typecheck load chaos chaos-outage results destroy
COMPOSE = docker compose --env-file .env -f infra/docker-compose.yml

install:            ## create .venv with dev dependencies
	python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'

.env:               ## a fresh random Fernet key per machine, kept out of git
	python3 scripts/gen_env.py

up: .env            ## build and start every service, migrate, seed two test merchants, wait until healthy
	$(COMPOSE) up -d --build --wait --wait-timeout 240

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
	.venv/bin/mypy libs services tests scripts load migrations/env.py

load: .env          ## load test at fixed rates, then 10,000 retrying clients; wipes local Compose data
	.venv/bin/python -m load.run rates --fresh --name load-local
	.venv/bin/python -m load.run storm --fresh --name storm-local

chaos: .env         ## kill the relay, the dispatcher and the API while payments run; wipes local data
	CHAOS=1 .venv/bin/pytest tests/chaos/test_kills.py -v

chaos-outage: .env  ## merchant down for 10 minutes with the real retry waits (about 50 minutes; wipes local data)
	CHAOS=1 CHAOS_OUTAGE=1 .venv/bin/pytest tests/chaos/test_outage.py -v -s

results:            ## rebuild the README's results tables from docs/results
	.venv/bin/python -m load.summary --write README.md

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
