# Setup

How to run Call Insights on a Mac, how it is wired and how mod_audio_tap is tested.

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

## System architecture

![Softphone, Kamailio and FreeSWITCH feed the live receiver and the post-call worker, which call models on the Mac](images/system.png)

The host relay and host proxy between the containers and the models are not drawn. Ports, file formats and the API are in [CONTRACTS.md](CONTRACTS.md).
