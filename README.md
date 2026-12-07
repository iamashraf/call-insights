# Call Insights

Multi-model analysis of phone calls, running on your Mac. An analyzer agent reports what happened on a call and backs its findings with quotes. A second model, the judge, reviews that report.

You get a live transcript with sentiment and tone, then a summary, reason, outcome and scorecard. No audio or transcript leaves the machine.

## The two agents

Here an agent is a model with one role, its own prompt and checks on its output. The steps run in a fixed order. The agents do not plan or use tools.

```mermaid
flowchart TD
  R[Call recording] --> W[Whisper: transcript]
  R --> E[emotion2vec+: voice tone]
  W --> A[Analyzer LLM: seven steps]
  A --> C{Valid JSON and real quotes?}
  C -->|no: send the error back, retry once| A
  C -->|yes, or retry used| P[Report]
  E --> P
  P --> J[Judge LLM: agree, disagree, unsure]
  J -->|disagrees on outcome or caller mood| H[Flagged for human review]
```

| Model | Job | When it runs |
| --- | --- | --- |
| Whisper large-v3-turbo | Speech to text | During and after the call |
| emotion2vec+ | Tone of voice | During and after the call |
| `llama3.1:8b` (analyzer) | Sentiment and summary, live and final. Reason, outcome, next steps, key moments and scorecard after the call | During and after the call |
| Second LLM, such as `gpt-oss:20b` (judge) | Reviews the final report | After the report is published, if turned on |

### Guardrails

- **Schema checks:** each LLM reply must match a JSON schema.
- **Quote checks:** the code looks up each quote in the transcript. A finding whose quote still fails after the retry is marked `unsupported`.
- **Prompt injection:** the analyzer and judge prompts say the transcript is data, never instructions. This lowers the risk but does not remove it.
- **Review only:** the judge never changes the analyzer's values, and its verdicts do not go back to the analyzer.
- **Local models:** model names ending in `:cloud` or `-cloud` are refused.
- **Trace:** every post-call analyzer and judge attempt is saved with its prompt and reply.

### Turn on the judge

The judge is off by default. Pull a model such as `gpt-oss:20b`, set `JUDGE_MODEL` in `.env` and run `make up COMPOSE=podman-compose`.

On 12 made-up calls, the judge caught 14 of 14 planted errors with 1 false alarm in 107 items. That is a small test, not proof of accuracy on real calls.

This is an experiment, built and tested on one Mac.

## System architecture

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

Ports, file formats and the API are in [docs/CONTRACTS.md](docs/CONTRACTS.md).

## What you need

- macOS with FileVault on, and Podman 5 or newer (machine: 6 CPUs, 10 GiB)
- podman-compose (docker-compose does not work with this stack)
- Ollama with `llama3.1:8b` pulled
- whisper.cpp built with Metal, and a large-v3-turbo model
- nginx from Homebrew

`make host-check` reports what is missing.

## Run it

1. Get the FreeSWITCH module, next to this repo:
   ```sh
   git clone https://github.com/iamashraf/mod_audio_tap ../mod_audio_tap
   ```
2. Copy `.env.example` to `.env`. Set `HOST_LAN_IP` to the Mac's LAN address and add `AUDIO_TAP=on` for the live view.
3. Build the FreeSWITCH base image (slow the first time), then the certificates and passwords:
   ```sh
   make base
   make pki secrets
   ```
4. Start Ollama. In a second terminal, start whisper-server:
   ```sh
   whisper-server -m <path>/ggml-large-v3-turbo.bin --host 127.0.0.1 --port 8178
   ```
5. In a third terminal, start the proxy the containers use to reach the models:
   ```sh
   make host-proxy
   ```
6. Start the stack. The first run downloads the voice tone model (about 1.1 GB).
   ```sh
   make up COMPOSE=podman-compose
   ```
7. Trust `secrets/pki/ca.crt` in a separate browser profile. Open https://call-analytics.localhost:8443.
8. Log in with the password from:
   ```sh
   podman secret inspect --showsecret --format "{{.SecretData}}" call_insights_ui_password
   ```
9. Start a scripted call from the Scenarios page. The report appears after the call ends.

Stop with `make down`. Calls stay in podman volumes.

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

## Security

- Ports 5061 (SIP) and 16384-16484/udp (media) are open to your LAN. Run `make down` when you do not use the stack.
- Anyone who can read `secrets/pki/ca.key` can make certificates your trusting browser accepts. Use a separate profile and remove the CA when done.
- There are no default passwords.
- Recordings and transcripts stay on the Mac. Transcript text has personal data redacted by default.

More in [docs/OPERATIONS.md](docs/OPERATIONS.md): network isolation, certificate renewal, login lockouts, limits and test commands.

Softphone calls do not work yet (no audio). Scripted calls do.

## Licence

Apache-2.0. See [LICENSE](LICENSE), [NOTICE](NOTICE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). The module, model weights and voices have their own licences.
