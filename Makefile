# Call Insights. Every tool runs in a container; nothing is installed on the Mac.
-include .env
export

PODMAN ?= podman
COMPOSE ?= podman compose
# The model the eval sets and scenario runs were measured with. A value in .env wins.
OLLAMA_MODEL ?= llama3.1:8b
# docker-compose (podman's default provider here) rejects external podman secrets.
export PODMAN_COMPOSE_PROVIDER ?= podman-compose
KTEST = $(COMPOSE) -f compose.yaml -f tests/e2e/compose.kamailio.yaml --profile test

# Tool images, pinned by digest.
UV_IMG       = ghcr.io/astral-sh/uv:python3.12-trixie-slim@sha256:e887a80d56c5de4f852a9e3af036fb659f5bdf8d630f78bbd946ebcaa56719e0
NODE_IMG     = docker.io/library/node:24-trixie-slim@sha256:83079001d4ca6bf276035aa1c7b819b9542fc87a858a4fdc52ccc014bbf92143
GITLEAKS_IMG = docker.io/zricethezav/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f
TRIVY_IMG    = docker.io/aquasec/trivy:0.76.2@sha256:8f6bb947dbc528902e11f2f5be52f7b519f6a39d5d148f41166f2040499768fb
HADOLINT_IMG = docker.io/hadolint/hadolint:v2.15.1@sha256:32dac94127fd60b7b7e3fbfc65e1383b9b5e25c9bfd7b8536de7a539fe68a12d
NGINX_IMG    = docker.io/library/nginx:1.30.8-alpine@sha256:8eb04fe3b385090e9aa02961f77398ad09b6bf33ab07f6669a5bb7acce22c0d3
RUFF_VERSION = 0.17.6
PIP_AUDIT_VERSION = 2.10.1

RUN   = $(PODMAN) run --rm --cap-drop ALL --security-opt no-new-privileges
SRC   = -v "$(CURDIR):/src:ro,Z" -w /src
IMAGES = kamailio freeswitch esl-filter rec-controller tap-receiver insights-worker api scenario-runner ui host-relay \
         freeswitch-egress
CONTAINERFILES = $(shell git ls-files '*Containerfile')
# The FreeSWITCH base image that `make base` builds (ARG BASE in freeswitch/Containerfile).
FS_BASE = $(shell sed -n 's/^ARG BASE=//p' freeswitch/Containerfile)
# Base images are digest-pinned; distro packages follow the distro's security updates.
HADOLINT_IGNORE = --ignore DL3008 --ignore DL3018

.PHONY: help up down build need-base pki pki-rotate secrets prompts host-check host-proxy hooks scenario eval eval-judge \
        module-src base test test-infra test-py test-ui e2e e2e-kamailio security lint-containers ruff pip-audit \
        npm-audit gitleaks trivy tls-check check

help:
	@echo "up down build base module-src pki pki-rotate secrets prompts host-check host-proxy hooks"
	@echo "test (unit) test-infra e2e (needs secrets) e2e-freeswitch e2e-fake e2e-tap security tls-check check-loopback check"
	@echo "scenario NAME=<id> eval SET=tuning|holdout eval-judge JUDGE_MODEL=<model>"

# --- stack ---
# model-fetch runs before `up`, not as a depends_on: podman refuses to start or restart a container whose
# dependency has exited, so a worker that crashed would stay down.
up: need-base pki secrets prompts
	$(COMPOSE) build
	$(COMPOSE) run --rm model-fetch
	$(COMPOSE) up -d

down:
	$(COMPOSE) down

build: need-base prompts
	$(COMPOSE) build

# Listed first by `up` and `build`, so a missing module clone or base image stops them before pki and secrets.
need-base: module-src
	@$(PODMAN) image exists $(FS_BASE) || { echo "need-base: no image $(FS_BASE); run make base first (see docs/SETUP.md)" >&2; exit 1; }

# The pinned mod_audio_tap commit (freeswitch/mod_audio_tap.commit), exported to build/mod_audio_tap.
module-src:
	sh scripts/module-src.sh

# localhost/freeswitch-base, from the same commit. Slow the first time; run it once before `build`.
base: module-src
	$(MAKE) -C build/mod_audio_tap base

pki:
	sh pki/dev-ca.sh

pki-rotate:
	sh pki/dev-ca.sh --rotate

secrets:
	sh scripts/secrets.sh

prompts:
	@[ -s freeswitch/sounds/ivr/no_agents.wav ] || sh scripts/render-prompts.sh

scenario:
	@[ -n "$(NAME)" ] || { echo "usage: make scenario NAME=<id>"; exit 1; }
	$(COMPOSE) run --rm scenario-runner python -m scenario_runner run "$(NAME)"

host-check:
	sh scripts/host-check.sh

# TLS + mTLS proxy in front of Ollama and whisper-server. Runs natively (nginx from host-check);
# pid and temp files go to a new private folder under $TMPDIR.
host-proxy:
	d=$$(mktemp -d "$${TMPDIR:-/tmp}/host-proxy.XXXXXX") && nginx -p "$$d/" -c "$(CURDIR)/host-proxy/nginx.conf" -e stderr -g 'daemon off;'

hooks:
	git config core.hooksPath .githooks

# --- tests ---
test: test-infra test-py test-ui

test-infra:
	$(PODMAN) build -q -t localhost/call-insights-pki pki >/dev/null
	$(RUN) --network none $(SRC) localhost/call-insights-pki sh tests/e2e/test_pki.sh
	$(PODMAN) build -q -t localhost/call-insights-kamailio kamailio >/dev/null
	$(RUN) --network none $(SRC) --entrypoint sh localhost/call-insights-kamailio tests/e2e/test_kamailio_provision.sh
	sh tests/e2e/test_host_check.sh
	sh tests/e2e/test_pki_guard.sh
	sh tests/e2e/test_module_src.sh
	$(RUN) --network none $(SRC) docker.io/library/debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0 \
	  sh tests/e2e/test_freeswitch_entrypoint.sh
	PODMAN="$(PODMAN)" PROXY_IMG=$(NGINX_IMG) UV_IMG=$(UV_IMG) sh tests/e2e/test_host_proxy.sh
	PODMAN="$(PODMAN)" PROXY_IMG=$(NGINX_IMG) UV_IMG=$(UV_IMG) sh tests/e2e/test_ui_proxy.sh
	$(RUN) --network none $(SRC) --tmpfs /run/kamailio:mode=1777 -e HOST_LAN_IP=192.0.2.1 -e SECRETS_DIR=/tmp/s \
	  --entrypoint sh localhost/call-insights-kamailio -c 'mkdir -p /tmp/s && printf pw > /tmp/s/sip_password_1001 && \
	  sh kamailio/provision.sh && kamailio -c -f /etc/kamailio/kamailio.cfg >/dev/null 2>&1' && echo "ok   kamailio.cfg parses"
	HOST_LAN_IP=$${HOST_LAN_IP:-192.0.2.1} $(COMPOSE) config -q

T ?=
test-py:
	$(RUN) $(SRC) -e UV_CACHE_DIR=/tmp/uv -e UV_PROJECT_ENVIRONMENT=/tmp/venv --tmpfs /tmp:exec $(UV_IMG) \
	  sh -c 'uv sync --frozen --all-packages && uv run --frozen pytest -q -p no:cacheprovider $(T)'

test-ui:
	$(RUN) -v "$(CURDIR)/ui:/ui:ro,Z" --tmpfs /tmp:exec $(NODE_IMG) \
	  sh -c 'cp -r /ui /tmp/ui && cd /tmp/ui && npm ci --ignore-scripts && npm run typecheck && npm test -- $(T)'

# Sentiment accuracy on eval/$(SET).jsonl with the real model. Needs `make host-proxy` running. Mounts the
# insights-worker client key, read-only, into this tool container.
eval:
	@case "$(SET)" in tuning|holdout) ;; *) echo "usage: make eval SET=tuning|holdout"; exit 1;; esac
	$(RUN) $(SRC) -e UV_CACHE_DIR=/tmp/uv -e UV_PROJECT_ENVIRONMENT=/tmp/venv --tmpfs /tmp:exec \
	  --secret call_insights_ca_crt,target=ca.crt \
	  --secret call_insights_tls_crt_insights-worker,target=tls.crt \
	  --secret call_insights_tls_key_insights-worker,target=tls.key \
	  -e OLLAMA_URL=https://host.containers.internal:9443/ollama -e OLLAMA_MODEL $(UV_IMG) \
	  sh -c 'uv sync --frozen --all-packages && uv run --frozen python -m insights_worker.evaluate eval/$(SET).jsonl'

# Planted errors the judge model catches on eval/judge.jsonl. Same needs and mounts as `eval`.
eval-judge:
	@[ -n "$(JUDGE_MODEL)" ] || { echo "usage: make eval-judge JUDGE_MODEL=<model>"; exit 1; }
	$(RUN) $(SRC) -e UV_CACHE_DIR=/tmp/uv -e UV_PROJECT_ENVIRONMENT=/tmp/venv --tmpfs /tmp:exec \
	  --secret call_insights_ca_crt,target=ca.crt \
	  --secret call_insights_tls_crt_insights-worker,target=tls.crt \
	  --secret call_insights_tls_key_insights-worker,target=tls.key \
	  -e OLLAMA_URL=https://host.containers.internal:9443/ollama -e OLLAMA_MODEL -e JUDGE_MODEL $(UV_IMG) \
	  sh -c 'uv sync --frozen --all-packages && uv run --frozen python -m insights_worker.evaluate_judge eval/judge.jsonl'

e2e: e2e-kamailio

.PHONY: e2e-clean e2e-freeswitch

# Kamailio routing, auth and limits, with SIPp and a SIPp stand-in for FreeSWITCH.
e2e-kamailio:
	$(PODMAN) build -q -t localhost/call-insights-kamailio kamailio >/dev/null
	$(PODMAN) build -q -t localhost/call-insights-sipp tests/e2e/sipp >/dev/null
	$(KTEST) up -d kamailio fake-freeswitch
	@# Fail fast instead of letting a crash-looping container sit behind its restart policy.
	sleep 5; $(PODMAN) logs call-insights_kamailio_1 2>&1 | grep -qE 'provision: [0-9]+ SIP users' || { $(PODMAN) logs call-insights_kamailio_1; $(MAKE) e2e-clean; exit 1; }
	$(KTEST) run --rm sipp basic; s1=$$?; \
	$(KTEST) run --rm sipp brute; s2=$$?; \
	$(KTEST) run --rm sipp flood; s3=$$?; \
	$(MAKE) e2e-clean; [ $$s1 = 0 ] && [ $$s2 = 0 ] && [ $$s3 = 0 ]

# The real FreeSWITCH (needs localhost/freeswitch-base, `make base`) behind Kamailio, with the ESL path
# (ghostunnel -> esl-filter -> ESL).
e2e-freeswitch: prompts module-src
	$(PODMAN) build -q -t localhost/call-insights-kamailio kamailio >/dev/null
	$(PODMAN) build -q -t localhost/call-insights-sipp tests/e2e/sipp >/dev/null
	$(COMPOSE) build freeswitch esl-filter freeswitch-egress
	$(COMPOSE) up -d kamailio freeswitch-net freeswitch-egress freeswitch esl-filter esl-proxy esl-proxy-runner
	sleep 20
	$(COMPOSE) --profile test run --rm sipp freeswitch; s=$$?; \
	$(PODMAN) exec call-insights_freeswitch_1 sh -c 'p=$$(cat /run/freeswitch/esl_admin) && \
	  fs_cli -H 127.0.0.1 -P 8021 -p "$$p" -x "show api" > /tmp/api.txt && fs_cli -H 127.0.0.1 -P 8021 -p "$$p" -x "show application" > /tmp/app.txt && \
	  grep -q "^uuid_exists," /tmp/api.txt && grep -q "^playback," /tmp/app.txt && \
	  ! grep -Eq "^(system|bg_system|spawn|bg_spawn|spawn_stream)," /tmp/api.txt && ! grep -Eq "^(system|bgsystem)," /tmp/app.txt' \
	  && echo "ok   system/spawn API commands and system/bgsystem apps are not registered" \
	  || { echo "FAIL system commands are registered (or fs_cli failed)"; s=1; }; \
	$(RUN) --user 10001:10001 -v call-insights_recordings:/recordings --entrypoint sh localhost/call-insights-sipp -c \
	  'f=$$(ls /recordings/*.wav | head -n 1) && cat "$$f" >/dev/null && mv "$$f" "$$f.moved" && echo "ok   UID 10001 reads and moves $$f"' \
	  || { echo "FAIL UID 10001 reads and moves a recording"; s=1; }; \
	$(RUN) --network call-insights_internal --entrypoint sh localhost/call-insights-sipp -c \
	  'for t in host.containers.internal:11434 host.containers.internal:8178 192.168.127.254:11434 1.1.1.1:443; do \
	     nc -z -w 3 $${t%:*} $${t#*:} 2>/dev/null && { echo "reached $$t"; exit 1; }; done; exit 0' \
	  && echo "ok   internal network reaches neither the Mac (Ollama, whisper) nor the internet" \
	  || { echo "FAIL internal network has a route out"; s=1; }; \
	$(PODMAN) exec call-insights_freeswitch_1 bash -c 'for t in host.containers.internal:11434 192.168.127.254:11434 192.168.127.1:80; do \
	     timeout 5 bash -c "exec 3<>/dev/tcp/$${t%:*}/$${t#*:}" 2>/dev/null && { echo "reached $$t"; exit 1; }; done; exit 0' \
	  && echo "ok   freeswitch reaches neither the Mac's loopback nor gvproxy" \
	  || { echo "FAIL freeswitch reaches the host side"; s=1; }; \
	$(PODMAN) rm -f -t 2 call-insights_esl-proxy_1 call-insights_esl-proxy-runner_1 call-insights_esl-filter_1 \
	  call-insights_freeswitch_1 call-insights_freeswitch-egress_1 call-insights_freeswitch-net_1 call-insights_kamailio_1 >/dev/null; exit $$s

# Live audio from mod_audio_tap through rec-controller, tap-receiver, insights-worker and api,
# with fake model endpoints (tests/e2e/fake). Needs AUDIO_TAP=on and the module clone.
.PHONY: e2e-fake
e2e-fake: prompts module-src
	@[ "$(AUDIO_TAP)" = on ] || { echo "e2e-fake: set AUDIO_TAP=on"; exit 1; }
	$(PODMAN) build -q -t localhost/call-insights-kamailio kamailio >/dev/null
	$(PODMAN) build -q -t localhost/call-insights-sipp tests/e2e/sipp >/dev/null
	FAKE="$(COMPOSE) -f compose.yaml -f tests/e2e/fake/compose.fake.yaml --profile fake" RUN="$(RUN)" \
	  PODMAN="$(PODMAN)" sh tests/e2e/fake/run.sh

# Every mod_audio_tap feature, live, on the running stack (compose project PROJECT, default judgetest).
# Uses no model: recreates tap-receiver with LIVE_MAX_CALLS=0 and stops insights-worker, then restores both.
# CONFERENCE=on also recreates freeswitch with a test-only conference.conf.xml for the mute case.
.PHONY: e2e-tap
e2e-tap:
	PODMAN="$(PODMAN)" COMPOSE="$(COMPOSE)" PROJECT="$(or $(PROJECT),call-insights)" CONFERENCE="$(CONFERENCE)" \
	  sh tests/e2e/tap/run.sh

# podman-compose down can hang; remove the two containers directly.
e2e-clean:
	-$(PODMAN) rm -f -t 2 call-insights_kamailio_1 call-insights_fake-freeswitch_1 >/dev/null

# --- security ---
security: ruff pip-audit npm-audit gitleaks lint-containers trivy tls-check

ruff:
	$(RUN) $(SRC) -e UV_CACHE_DIR=/tmp/uv $(UV_IMG) uvx ruff@$(RUFF_VERSION) check --no-cache .

pip-audit:
	@[ -f uv.lock ] || { echo "pip-audit: uv.lock is missing"; exit 1; }
	$(RUN) $(SRC) -e UV_CACHE_DIR=/tmp/uv $(UV_IMG) sh -c \
	  'uv export --frozen --all-packages --no-emit-workspace --format requirements-txt -o /tmp/req.txt && \
	   uvx pip-audit@$(PIP_AUDIT_VERSION) --strict --disable-pip --require-hashes -r /tmp/req.txt'

npm-audit:
	@[ -f ui/package-lock.json ] || { echo "npm-audit: ui/package-lock.json is missing"; exit 1; }
	$(RUN) -v "$(CURDIR)/ui:/ui:ro,Z" -w /ui $(NODE_IMG) npm audit --audit-level=high

# Scans all git history (as patches) and the staged tree; secrets/ is never tracked.
gitleaks:
	git log -p --all --full-history | $(RUN) -i --network none $(GITLEAKS_IMG) stdin --redact --no-banner

lint-containers:
	@for f in $(CONTAINERFILES); do echo "hadolint $$f"; \
	  $(RUN) -i --network none $(HADOLINT_IMG) hadolint $(HADOLINT_IGNORE) - < $$f || exit 1; done

# One tar name per image: the VM's view of the Mac folder goes stale on a reused name.
trivy:
	@d=$$(mktemp -d); trap 'rm -rf "$$d"' EXIT; for i in $(IMAGES); do img=localhost/call-insights-$$i; \
	  $(PODMAN) image exists $$img || { echo "trivy: $$img not built (make build)"; exit 1; }; \
	  $(PODMAN) save -q -o "$$d/$$i.tar" $$img && \
	  $(RUN) -v trivy-cache:/root/.cache -v "$$d:/in:ro" $(TRIVY_IMG) image --quiet \
	    --input /in/$$i.tar --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 || exit 1; \
	  rm -f "$$d/$$i.tar"; done

# Live TLS checks against the running stack (make up first). TLS 1.1 is offered with the
# client's security level at 0, so a refusal must come from the server (protocol_version alert).
tls-check:
	$(RUN) --network host --entrypoint sh localhost/call-insights-sipp -c '\
	  for p in 5061 8443; do \
	    openssl s_client -connect 127.0.0.1:$$p -tls1_1 -cipher "DEFAULT:@SECLEVEL=0" </dev/null 2>&1 | grep -qi "alert protocol version" \
	      || { echo "FAIL $$p: no protocol_version alert for TLS 1.1"; exit 1; }; \
	    openssl s_client -connect 127.0.0.1:$$p -tls1_2 </dev/null >/dev/null 2>&1 || { echo "FAIL $$p: no TLS 1.2"; exit 1; }; \
	    echo "ok   $$p: TLS 1.2+ only"; done'

# Live check that no container but host-relay reaches this Mac's loopback (make up and make host-proxy first).
.PHONY: check-loopback
check-loopback:
	PODMAN="$(PODMAN)" sh scripts/check-loopback-isolation.sh

check: test security
