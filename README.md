# Call Insights

Call Insights records phone calls on a local FreeSWITCH switch and analyses them with local models. During a call it shows a live transcript with sentiment and tone. After the call it writes a summary, the reason for the call, the outcome and a scorecard, each with quotes from the transcript.

It is a working experiment, built and tested on one Mac. No audio or transcript leaves the machine.

## How a call flows

A call reaches FreeSWITCH, which records both sides to a stereo file. With the tap on, the module mod_audio_tap also streams the audio to tap-receiver for the live view. When the call ends, insights-worker analyses the recording.

```mermaid
flowchart LR
  P[Softphone] -->|SIP/TLS, SRTP| K[Kamailio]
  K --> F[FreeSWITCH]
  S[scenario-runner] -->|ESL: place call| F
  C[rec-controller] -->|ESL: start tap| F
  F -->|recording| W[insights-worker]
  F -->|mod_audio_tap| T[tap-receiver]
  T -->|live turns| A[api]
  C -->|call ended| W
  W -->|insights.json| A
  T --> R[host-relay]
  W --> R
  R --> H[host proxy :9443]
  H --> M[Ollama and whisper-server on the Mac]
  A --> U[ui :8443] --> B[Browser]
```

| Service | Folder | Job |
| --- | --- | --- |
| kamailio | `kamailio/` | SIP registrar for softphones, routes calls to FreeSWITCH |
| freeswitch | `freeswitch/` | answers calls, records them, runs mod_audio_tap |
| rec-controller | `services/rec_controller/` | watches calls over ESL (the FreeSWITCH event socket), starts the tap, queues the analysis |
| tap-receiver | `services/tap_receiver/` | stores the tap audio, runs the live transcript, sentiment and tone |
| insights-worker | `services/insights_worker/` | post-call analysis, call quality, optional judge |
| api | `services/api/` | stores calls, serves the browser |
| ui | `ui/`, `nginx/` | the web app behind nginx |
| scenario-runner | `services/scenario_runner/` | places scripted test calls with synthetic voices |
| host-relay | `host-relay/` | forwards the workers' model calls to the host proxy, nothing else |

Every hop uses TLS. The internal services also check each other's client certificates. Details:
- [docs/CONTRACTS.md](docs/CONTRACTS.md): ports, file formats, the api
- [docs/QUALITY.md](docs/QUALITY.md): the call quality panel
- [GLOSSARY.md](GLOSSARY.md): terms

## What you need

- macOS with Podman 5 or newer. The podman machine needs 6 CPUs and 10 GiB of memory.
- podman-compose (see [Compose runner](#compose-runner)).
- Ollama on `127.0.0.1:11434` with `llama3.1:8b` pulled.
- whisper.cpp built with Metal, running `whisper-server` on `127.0.0.1:8178` with a large-v3 or large-v3-turbo model.
- nginx from Homebrew, for the host proxy.
- FileVault on, because recordings sit on this disk.
- git, and a clone of mod_audio_tap (Quick start, step 2).

`make host-check` reports each item and changes nothing. It also reports python 3.12, uv and Node 24.

### Compose runner

Use podman-compose. docker-compose rejects the external podman secrets this stack uses. The Makefile runs `podman compose` with `PODMAN_COMPOSE_PROVIDER=podman-compose`.

To call podman-compose directly, add `COMPOSE=podman-compose` to a make command, as the examples below do.

## Quick start

1. Check the Mac:
   ```sh
   make host-check
   ```
2. Clone the FreeSWITCH module next to this repo. The build uses the commit named in `freeswitch/mod_audio_tap.commit`.
   ```sh
   git clone https://github.com/iamashraf/mod_audio_tap ../mod_audio_tap
   ```
   To use a clone somewhere else, set `AUDIO_TAP_SRC`.
3. Copy `.env.example` to `.env`. Set `HOST_LAN_IP` to the Mac's LAN address. Add `AUDIO_TAP=on` for the live view (see [Live tap](#live-tap)).
4. Build the FreeSWITCH base image. This is slow the first time.
   ```sh
   make base
   ```
5. Create the dev CA, the certificates and the passwords as podman secrets:
   ```sh
   make pki secrets
   ```
6. Start Ollama and whisper-server, both on 127.0.0.1:
   ```sh
   whisper-server -m <path>/ggml-large-v3-turbo.bin --host 127.0.0.1 --port 8178
   ```
7. In a second terminal, start the host proxy. It needs the certificates from step 5.
   ```sh
   make host-proxy
   ```
8. Build and start the stack:
   ```sh
   make up COMPOSE=podman-compose
   ```
   The first run also downloads the voice tone model (about 1.1 GB).
9. Trust `secrets/pki/ca.crt` in a separate browser profile (see [Dev CA](#dev-ca)). Open https://call-analytics.localhost:8443 and log in with the [UI password](#ui-password).
10. Place a scripted call from the UI's scenario list, or:
    ```sh
    make scenario NAME=password-reset COMPOSE=podman-compose
    ```
    The command returns before the call ends. Wait for the analysis before you start the next call.

`make up` and `make build` stop first, with a one-line message, when `../mod_audio_tap` or the base image is missing.

### Live tap

`AUDIO_TAP` decides whether FreeSWITCH loads mod_audio_tap. `compose.yaml` defaults it to `off`, so a plain `make up` gives no live transcript. The post-call analysis works either way, because it reads the recording.

`freeswitch/Containerfile` defaults to `on`, but compose always passes its own value.

### Stop and remove

- `make down` stops the stack. Calls stay in the podman volumes.
- Remove the data: `podman volume rm call-insights_calls-data call-insights_recordings call-insights_scenarios-build call-insights_model-cache`
- Remove the secrets: `podman secret ls -q --filter name=call_insights_ | xargs podman secret rm`, then delete `secrets/`.
- Remove the dev CA from the browser profile, or delete the profile.

## Softphone call

Not working yet. A softphone registers and connects, but hears no audio.

FreeSWITCH puts the container's address in its answer, because `freeswitch/conf` sets the external RTP address without the external SIP address. Scenario calls are not affected: they stay inside the podman network.

`HOST_LAN_IP=127.0.0.1`, for a softphone on the same Mac, does not work either. FreeSWITCH treats 127.0.0.1 as its own container.

Setup, for when the fix lands:
- Two accounts: `1001` (caller) and `2000` (agent). Domain `HOST_LAN_IP`, port 5061, transport TLS, SRTP mandatory.
- The caller dials `1000`. FreeSWITCH plays a short IVR, then rings `2000`.
- Trust `secrets/pki/ca.crt` in the softphone.
- Password: `podman secret inspect --showsecret --format "{{.SecretData}}" call_insights_sip_password_1001` (or `_2000`)

## Testing mod_audio_tap

[mod_audio_tap](https://github.com/iamashraf/mod_audio_tap) streams call audio from FreeSWITCH over a websocket. This repo tests it live, with a real FreeSWITCH, real calls and the real receiver.

With the stack running and `AUDIO_TAP=on`:
```sh
make e2e-tap COMPOSE=podman-compose
```
It needs no models and takes about 6 minutes. It recreates tap-receiver, stops insights-worker while it runs, and removes its own test calls afterwards.

| Area | What is checked |
| --- | --- |
| Control | start, status, stop reasons, pause and resume, reload, unload refused while taps run |
| Audio | frame counts, one channel per party, silence kept in time, SIP hold, mute |
| Failures | receiver restart, frozen receiver, ping timeout, reconnect and resume, dropped frames marked `partial` |
| Limits and security | tap limit, concurrent calls, wrong token, missing or wrong client certificate, `ws://` refused |

`make e2e-tap CONFERENCE=on` adds conference mute and hold, using a test-only config.

Last run on 2026-12-06 with module commit `fd1d83d`: 224 checks passed, none failed. The conference case failed once on a bug in the test; after the fix, the saved results of that run passed.

Some behaviour is not driven live, for example a stop sent by the server, because this receiver never sends one. Receiver unit tests are in `services/tap_receiver/tests/`. The module's own tests live in its repository.

## Optional LLM judge

A second local model can review the analysis. It returns `agree`, `disagree` or `unsure` for the summary, reason, outcome, mood trend and each list item. It never changes the analysis.

A `disagree` on the outcome or the mood trend marks the call for review.

The judge is off by default. To turn it on:
1. Pull a local model in Ollama, for example `gpt-oss:20b`.
2. Set `JUDGE_MODEL=<model>` in `.env`.
3. Rebuild and restart: `make up COMPOSE=podman-compose`. The api, insights-worker and ui must be rebuilt together, because older ones reject the judge fields.

Notes:
- A `JUDGE_MODEL` exported in your shell also turns the judge on.
- Local models only. A model name ending in `:cloud` or `-cloud` is refused, because an Ollama cloud model would send the transcript off the Mac.
- Calls too long for the 8192-token context get judge status `failed`.
- `make eval-judge JUDGE_MODEL=<model>` checks the judge against planted errors in `eval/judge.jsonl`. Judge accuracy is not measured yet.

## Security

### What opens on the network

| Port | Service | Bound to |
| --- | --- | --- |
| 5061/tcp | Kamailio, SIP over TLS | all interfaces |
| 16384-16484/udp | FreeSWITCH media (SRTP) | all interfaces |
| 8443/tcp | ui | 127.0.0.1 |
| 9443/tcp | host proxy (nginx on the Mac) | 127.0.0.1 |

Kamailio and the media ports are reachable from your LAN, and from the internet if the Mac has a public address or a port forward. Only softphones need them. On a shared network, stop the stack when you do not use it.

Lockouts:
- Kamailio: 5 failed logins for one user from one address lock that user for 5 minutes. 20 failed logins from one address ban it for 5 minutes. All phones arrive from podman's forwarder address, so one ban blocks every softphone.
- UI login: 5 attempts a minute per client, 30 for everyone. Every browser also arrives from the forwarder address, so a wrong-password loop locks out everyone for a minute.

### UI password

`scripts/secrets.sh` creates a random 32-character password as the podman secret `call_insights_ui_password`. Read it with:
```sh
podman secret inspect --showsecret --format "{{.SecretData}}" call_insights_ui_password
```
The repo and the images hold no default passwords.

### Dev CA

`make pki` creates a private CA in `secrets/pki/` and signs every certificate with it.

The CA can only sign this stack's names and private-range IP addresses. The CA lasts 825 days and each certificate 180 days.

- Renew certificates: `make pki-rotate`.
- Replace the CA (expired, or made before the name limits): `make pki-rotate PKI_NEW_CA=1`. Then restart the stack and the host proxy, and trust the new `ca.crt`.
- A new service name or hostname must be added to the list in `pki/issue.sh`, followed by a CA replacement.

Whoever can read `secrets/pki/ca.key` can issue certificates that a browser trusting this CA accepts. Trust `ca.crt` only in a separate browser profile used for this app. Remove it from that profile when you are done.

### Containers and the Mac's loopback

podman forwards `host.containers.internal` to the Mac's loopback. A container with a route out could open any TCP port bound to 127.0.0.1 on the Mac: Ollama, whisper-server, your own databases and dev servers, and the podman machine's control API. The stack closes that path:

- tap-receiver and insights-worker sit only on networks with no route out. They reach the host proxy through host-relay, which shares only the `models` network with them. It forwards TCP to `host.containers.internal:9443` and nothing else, so TLS and client certificates pass through unchanged.
- freeswitch must stay on the `edge` network for the media ports. Its network namespace rejects new connections to the podman host side (192.168.127.0/24, 169.254.0.0/16 and the address of `host.containers.internal`). A one-shot container with only NET_ADMIN adds that rule, and freeswitch does not start until it is in place.
- The tone model is the one download the workers need. model-fetch, a one-shot container alone on its own network, downloads it into the `model-cache` volume and checks its sha256 values. `make up` runs it before starting the stack, and the workers load the model offline. A complete cache needs no network, so the stack also starts offline.
- `make check-loopback` checks both on a running stack, with a decoy listener on a random loopback port.

What stays open:

- host-relay itself can reach every loopback port. It has no shell and does not parse the traffic.
- freeswitch can still reach the LAN, the internet and Mac services bound to the LAN address. It also shares `internal` with the other services.
- model-fetch can also reach the loopback while it runs. It has no secrets and exits after the download or check.
- `make eval` and `make eval-judge` run tool containers on podman's default network, which still reaches the loopback.
- After a podman machine restart, run `make down` and then `make up`. Until then freeswitch stays down instead of starting without the rule.

Upgrading from an older checkout: run `make down`, then `podman network rm call-insights_internal` if it still exists (so it is recreated with the new address range), then `make up`. The host-proxy certificate already names `host-proxy`, so no new certificates are needed. model-fetch reuses a tone model already in `model-cache` after one check against the hub.

### Data

- Transcript text is redacted for personal data before it is stored or sent to the language model (`PII_REDACTION=on`, the default).
- Recordings and transcripts stay in podman volumes on the Mac.

## Limits and licences

### Limits

- macOS only: the scripts expect a podman machine, FileVault and a Metal build of whisper.cpp.
- Live analysis runs for at most 2 calls at once (`LIVE_MAX_CALLS`). Later calls get only the post-call analysis.
- The 8192-token context holds about 20,000 characters of transcript. Longer calls fail analysis.

### How it was tested

- `make test`: Python and UI unit tests, plus checks of the PKI, Kamailio config, host check and module export.
- `make e2e`: Kamailio routing, auth and limits with SIPp.
- `make e2e-freeswitch` and `make e2e-fake`: the real FreeSWITCH, and the live audio path with fake models.
- `make security`: ruff, pip-audit, npm audit, gitleaks, hadolint, trivy and TLS checks.
- `make eval SET=tuning|holdout`: sentiment accuracy on typed test sets. Measured on 2026-12-05 with `llama3.1:8b`: 94.2% tuning, 91.4% holdout.

### Licence

Apache-2.0. See [LICENSE](LICENSE), [NOTICE](NOTICE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

mod_audio_tap is a separate repository with its own licence. Model weights and voices (Llama 3.1, Whisper, emotion2vec+, Piper voices) are downloaded at build or run time. Their own licences apply, not this repo's.
