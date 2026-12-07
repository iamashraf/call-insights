# Operations

Detail you need to run Call Insights for more than a first try: network exposure, certificates, limits and checks.

## What opens on the network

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

## Dev CA

`make pki` creates a private CA in `secrets/pki/` and signs every certificate with it.

The CA can only sign this stack's names and private-range IP addresses. The CA lasts 825 days and each certificate 180 days.

- Renew certificates: `make pki-rotate`.
- Replace the CA (expired, or made before the name limits): `make pki-rotate PKI_NEW_CA=1`. Then restart the stack and the host proxy, and trust the new `ca.crt`.
- A new service name or hostname must be added to the list in `pki/issue.sh`, followed by a CA replacement.

Whoever can read `secrets/pki/ca.key` can issue certificates that a browser trusting this CA accepts. Trust `ca.crt` only in a separate browser profile used for this app. Remove it from that profile when you are done.

## Containers and the Mac's loopback

podman forwards `host.containers.internal` to the Mac's loopback. A container with a route out could open any TCP port bound to 127.0.0.1 on the Mac: Ollama, whisper-server, your own databases and dev servers, and the podman machine's control API. The stack closes that path:

- tap-receiver and insights-worker sit only on networks with no route out. They reach the host proxy through host-relay, which shares only the `models` network with them. host-relay forwards TCP to `host.containers.internal:9443` and nothing else, so TLS and client certificates pass through unchanged.
- freeswitch must stay on the `edge` network for the media ports. Its network namespace rejects new connections to the podman host side (192.168.127.0/24, 169.254.0.0/16 and the address of `host.containers.internal`). A one-shot container with only NET_ADMIN adds that rule, and freeswitch does not start until it is in place.
- The tone model is the one download the workers need. model-fetch, a one-shot container alone on its own network, downloads it into the `model-cache` volume and checks its sha256 values.
  - `make up` runs model-fetch before starting the stack, and the workers load the model offline.
  - A complete cache needs no network, so the stack also starts offline.
- `make check-loopback` checks both on a running stack, with a decoy listener on a random loopback port.

What stays open:

- host-relay itself can reach every loopback port. It has no shell and does not parse the traffic.
- freeswitch can still reach the LAN, the internet and Mac services bound to the LAN address. It also shares `internal` with the other services.
- model-fetch can also reach the loopback while it runs. It has no secrets and exits after the download or check.
- `make eval` and `make eval-judge` run tool containers on podman's default network, which still reaches the loopback.
- After a podman machine restart, run `make down` and then `make up`. Until then freeswitch stays down instead of starting without the rule.

Upgrading from an older checkout:

1. Run `make down`.
2. Run `podman network rm call-insights_internal` if the network still exists, so it is recreated with the new address range.
3. Run `make up`.

The host-proxy certificate already names `host-proxy`, so no new certificates are needed. model-fetch reuses a tone model already in `model-cache` after one check against the hub.

## Limits

- macOS only: the scripts expect a podman machine, FileVault and a Metal build of whisper.cpp.
- Live analysis runs for at most 2 calls at once (`LIVE_MAX_CALLS`). Later calls get only the post-call analysis.
- The 8192-token context holds about 20,000 characters of transcript. Longer calls fail analysis.

## Checks

- `make test`: Python and UI unit tests, plus checks of the PKI, Kamailio config, host check and module export.
- `make e2e`: Kamailio routing, auth and limits with SIPp.
- `make e2e-freeswitch` and `make e2e-fake`: the real FreeSWITCH, and the live audio path with fake models.
- `make security`: ruff, pip-audit, npm audit, gitleaks, hadolint, trivy and TLS checks.
- `make eval SET=tuning|holdout`: sentiment accuracy on typed test sets. Measured on 2026-12-05 with `llama3.1:8b`: 94.2% tuning, 91.4% holdout.

## Security

- Ports 5061 (SIP) and 16384-16484/udp (media) are open to your LAN. Run `make down` when you do not use the stack.
- Anyone who can read `secrets/pki/ca.key` can make certificates your trusting browser accepts. Use a separate profile and remove the CA when done.
- There are no default passwords.
- Recordings and transcripts stay on the Mac. Transcript text has personal data redacted by default.
