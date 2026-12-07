# Service contracts

What each service listens on, accepts, writes and sends. The code and tests (`tests/test_contracts.py`, the service test suites) follow this file. Change both together.

## Services, ports, identities
| Service | Listens (internal) | TLS server | Client certs it accepts |
| --- | --- | --- | --- |
| kamailio | 5061 SIP/TLS (published) | yes | optional (softphones); any dev-CA cert is still digest-challenged |
| kamailio internal | 5062 SIP/TLS (not published) | yes | freeswitch only; FreeSWITCH sends its outbound legs here (`sip:...@kamailio:5062;transport=tls`) |
| freeswitch | 5081 SIP/TLS; ESL 127.0.0.1:8021 | yes | kamailio |
| esl-proxy (ghostunnel, freeswitch netns) | 8022 | yes | rec-controller only; then esl-filter, then ESL `userauth rec-controller@esl:<esl_password>` |
| esl-proxy-runner (ghostunnel, freeswitch netns) | 8023 | yes | scenario-runner only; then esl-filter, then ESL `userauth scenario-runner@esl:<esl_password>` |
| tap-receiver | 9300 wss `/tap` | yes | freeswitch + bearer |
| insights-worker | 8100 | yes | rec-controller |
| api internal | 8200 | yes | rec-controller, tap-receiver, insights-worker |
| api public | 8000 HTTPS | yes | none (ui proxy verifies api cert) |
| ui (nginx) | 8443 published | yes | browser |
| host proxy (Mac) | 9443 `/ollama/*`, `/whisper/*` (prefix stripped); containers reach it only through host-relay | yes | tap-receiver, insights-worker |
| host-relay (alias `host-proxy`) | 9443, plain TCP to `host.containers.internal:9443` | no (passes TLS through) | tap-receiver, insights-worker (only they share network `models`); the host proxy checks the client cert |
| scenario-runner HTTP | 8300 | yes | api |

Certificates:

- Cert identity = service name (CN and DNS SAN).
- esl-proxy presents the `freeswitch` cert.
- The host proxy cert is `host-proxy` (the name clients dial, host-relay's alias), with an extra SAN host.containers.internal.
- Certs are mounted at `/run/secrets/{ca.crt,tls.crt,tls.key}`. Scripts `pki/dev-ca.sh` creates them as podman secrets.

Each mTLS server enforces the allowed client names, not only the CA. The Python servers take the name from the certificate CN, which must also be one of its DNS SANs (`insights.tls.peer_name`).

Run commands: `python -m api`, `python -m insights_worker`, `python -m rec_controller`, `python -m tap_receiver`, `python -m scenario_runner serve`. Images need the model extras: `tap_receiver[models]`, `insights_worker[models]`, `scenario_runner[piper]`.

## Networks
podman forwards `host.containers.internal` to the Mac's loopback, so a route out reaches every port bound to 127.0.0.1 there. Only host-relay and the one-shot model-fetch keep a route out.

| Network | Route out | Members |
| --- | --- | --- |
| `internal` | none (`internal: true`); subnet 172.31.250.0/24, dynamic addresses from 172.31.250.128/25 only, so the static .5 (kamailio) and .10 (freeswitch-net) stay free | kamailio, freeswitch-net (as `freeswitch`, 172.31.250.10), rec-controller, tap-receiver, insights-worker, api, scenario-runner, ui, sipp (test) |
| `models` | none (`internal: true`) | tap-receiver, insights-worker, host-relay (as `host-proxy`) |
| `edge` | yes | freeswitch-net only |
| `hostlink` | yes | host-relay only |
| `modelfetch` | yes | model-fetch only |

- freeswitch-net runs only `sleep`. It owns the namespace, the RTP ports and the `kamailio` host entry. freeswitch, freeswitch-egress, esl-filter, esl-proxy and esl-proxy-runner join it (`network_mode: service:freeswitch-net`), so it outlives their restarts.
- freeswitch-egress (one-shot, CAP_NET_ADMIN only) adds nft table `inet egress` there: established and related traffic passes, DNS to the `resolv.conf` name servers passes, and new connections to 192.168.127.0/24, 169.254.0.0/16 and the resolved `host.containers.internal` are rejected. Then it writes `readlink /proc/self/ns/net` to `/run/egress/ready` (volume `freeswitch-egress`, read-only in freeswitch).
- The freeswitch entrypoint waits up to `EGRESS_WAIT` seconds for that file to hold its own namespace id, else exits. A missing rule keeps freeswitch down; it never runs without it.
- host-relay is nginx stream with no shell: listen 9443, `proxy_pass host.containers.internal:9443`, idle timeout 15 minutes. `scripts/check-loopback-isolation.sh` (`make check-loopback`) checks all of this on a running stack.
- model-fetch runs `insights.tone.fetch()` and exits. It uses the tap-receiver image with `python -m insights.tone`, has no ports, caps or secrets, has a read-only root and mounts only `model-cache`.
  - If `$MODELSCOPE_CACHE/.emotion2vec_plus_base.path` names a snapshot whose files match the sha256 values in `tone.FILES`, it exits 0 without the network.
  - Otherwise it downloads the pinned revision, checks it, and only then records the path.
  - A mismatch exits non-zero and records nothing.
- `make up` runs model-fetch (`run --rm`) before `up -d`.
- tap-receiver and insights-worker have no `depends_on` on model-fetch. podman refuses to start or restart a container whose dependency has exited, so a crashed worker would stay down.
- tap-receiver and insights-worker load the recorded snapshot offline and check the same hashes. They never call the downloader. Without a checked snapshot, `warm()` fails and they run with tone `unknown`.

## Secrets (files in /run/secrets) and env
Secrets: `audio_tap_token`, `esl_password` (each ESL client gets its own; FreeSWITCH holds both as `esl_password_<client>`), `ui_password`, `session_key`, `sip_password_<user>`. mod_audio_tap reads `audio_tap_token` from its file; no FreeSWITCH variable holds it.
Env: `DATA_DIR=/data/calls`, `RECORDINGS_DIR=/recordings`, `SCENARIOS_DIR=/scenarios`, `HOST_LAN_IP`, `OLLAMA_MODEL`, `OLLAMA_URL=https://host-proxy:9443/ollama`, `WHISPER_URL=.../whisper`, `API_INTERNAL_URL=https://api:8200`, `JOBS_URL=https://insights-worker:8100/jobs`, `TAP_URL=wss://tap-receiver:9300/tap`, `ESL_HOST=freeswitch`, `ESL_PORT=8022` (rec-controller) / `8023` (scenario-runner), `RUNNER_URL=https://scenario-runner:8300`, `LIVE_MAX_CALLS=2`, `PII_REDACTION=on`.

Other env the code reads:

| Env | Read by | Default |
| --- | --- | --- |
| `UI_ORIGIN` (comma list of browser origins) | api | `https://localhost:8443`, `https://127.0.0.1:8443`, `https://call-analytics.localhost:8443` |
| `API_DB` | api | `$DATA_DIR/api.sqlite3` |
| `SECRETS_DIR` | api | `/run/secrets` |
| `SCENARIOS_BUILD_DIR` (rendered audio) | scenario-runner | `$SCENARIOS_DIR/build` |
| `PLAYBACK_DIR` (build dir as FreeSWITCH sees it) | scenario-runner | `/scenarios` |
| `PIPER_VOICES_DIR` | scenario-runner | `/voices` |
| `MODELSCOPE_CACHE` (tone model cache on volume `model-cache`; holds `.emotion2vec_plus_base.path`) | model-fetch, `insights.tone` | `~/.cache/modelscope` |
| `JUDGE_MODEL` (local Ollama model that reviews the analysis) | insights-worker | empty: judge off |
| `EGRESS_READY` (egress marker file), `EGRESS_WAIT` (seconds to wait for it) | freeswitch entrypoint, freeswitch-egress | `/run/egress/ready`, `60` |

Required, with no default: `OLLAMA_MODEL` (tap-receiver, insights-worker), `API_INTERNAL_URL` (tap-receiver, rec-controller), `JOBS_URL` and `TAP_URL` (rec-controller).

Python services run as UID/GID 10001; they share volume calls-data. freeswitch also uses GID 10001 and writes `/recordings` group-readable and group-writable.

## Call folder `<DATA_DIR>/<yyyy>/<mm>/<dd>/<uuid>/` (UTC date of call start)
- Files: `baseline-stereo.wav`, `tap-stereo.wav`, `tap-stats.json`, `metadata.json`, `insights.json`.
- When available, from rec-controller: `rtp-caller.json`, `rtp-agent.json`.
- When available, from insights-worker: `quality.json`, `trace.json`, `trace-failed.json`. See docs/QUALITY.md.

- Writes are atomic (temp file + rename).
- `uuid` must match a UUID regex before it touches a path.
- rec-controller and tap-receiver both date the folder from `call_started_at` (see FreeSWITCH channel contract).

Other files on the shared volume. `Storage.list` hides names that start with a dot.

| File | Owner | Meaning |
| --- | --- | --- |
| `<call folder>/.tap-stereo.wav.part` | tap-receiver | audio being written; published at finalize or at the next start |
| `<call folder>/.tap-stereo.wav.copy` | tap-receiver | temporary copy while a tap reopens |
| `<call folder>/tap-stereo.unreadable.wav` | tap-receiver | earlier audio that could not be reopened |
| `.tmp-*` beside any target | `insights.storage` | atomic write in progress |
| `<DATA_DIR>/pending/<uuid>.json` | rec-controller | answered call not yet completed: `{uuid,source,caller,callee,sip_call_id,started_at,ended_at}` |
| `<DATA_DIR>/api.sqlite3` | api | default database |
| `<call folder>/.job` | insights-worker | `writing`, `publish` (result not yet accepted by the api) or a count of jobs that killed the process |

Without a baseline recording there is no `metadata.json` and no job.

A call with no pending record (never seen answered) is recorded as source `softphone` with empty caller, callee and Call-ID. Its start time is estimated from the recording's last write and header duration. So an unreadable header can shift it, even to the next day.

- Storage reads refuse symlinks and anything that is not a regular file.
- insights-worker requires an `https` `API_INTERNAL_URL`.
- A rerun that dies between writing results runs again at the next start.
- A call whose job twice killed the worker is not requeued and gets `insights_failed` with reason `RepeatedCrash`.

Package `insights` (`services/insights`, shared by the Python services) exports:
- `insights.storage.Storage` protocol: `put(key:str,data:bytes)`, `get(key)->bytes`, `open_writer(key)->BinaryIO` (atomic on close), `list(prefix)->list[str]`, `find_call(uuid)->str|None` (the call folder), `path(key)->Path`; `LocalStorage(root: Path)` rejects traversal. `call_prefix(uuid, started_at: datetime)->str`.
- `insights.schemas`: pydantic `Metadata`, `TapStats`, `Insights`, `Findings`, `Trace`, `Turn`, `Event`, `Scenario`, `AudioQuality`, `LegRtp`.
- `insights.analysis`: `SENTIMENT_DEFINITION`, `REASON_CATEGORIES`, `SCORECARD`.
- `insights.redact.redact(text)->str`; `insights.logging.setup(service)` (JSON lines); `insights.tls.server_context(...)`, `client_context(...)`, `peer_name(peercert)`, `peer_allowed(peercert, names)`, `allowlist_protocol(names)`.
- `insights.clients`:
  - async `transcribe(wav_bytes)`
  - `chat(messages, schema, model=None, keep_alive=None, num_predict=None)`. The default model is `OLLAMA_MODEL`. It raises `CloudModelError` before any request for a name ending `:cloud` or `-cloud`, any case.
  - `chat_json(messages, schema)`
- `insights.tone`:
  - `fetch()` (model-fetch only, may download)
  - `await warm()` once at start (offline), then `await classify_async(pcm16k)->(label, conf)` (`classify` is the blocking form)
- `insights.vad.Segmenter(feed(pcm16k)->list[(start_s, pcm)])`

## JSON
metadata.json: `{call_uuid, sip_call_id, source:"softphone"|"scenario:<id>", caller, callee, started_at, ended_at, duration_s, tap:{status:"ok"|"partial"|"missing", frames_dropped, reconnects}, files:{baseline:{name,sha256}, tap:{name,sha256}|null}}`
tap-stats.json: `{frames_received, frames_missing, reconnects, gaps:[{at_ms,len_ms}], complete, next_seq}`

`next_seq` is the next seq the saved audio expects. It is absent in older files. It is null:

- after a crash recovery
- during a finalize, until the audio is published

A finalize writes it as null first, so a crash in between cannot leave an older value beside newer audio.

- If that first write fails, the audio is not published. It stays as the `.part` file, and recover() publishes it later with `next_seq` null. Publishing anyway would leave a stale `next_seq` with no `.part` for recover() to clear.
- Readers may briefly see this first write (`complete:false`, `next_seq:null`) before the final one.

Tail loss at stop:

- mod_audio_tap's `stop` carries `frames_sent` and `frames_dropped`, counted over the whole tap.
- Each captured frame gets a seq. The sum of the two counts every seq except a frame whose write failed (`tap_ws.c:1102`), because that frame is neither sent nor dropped.
- So the tail can be undercounted by one frame per failed write. It never invents loss.
- If the sum is above the next expected seq, tap-receiver adds the difference to `frames_missing` as a gap at the end of the file.
- After a receiver restart, the next expected seq comes from the saved `next_seq`. So frames sent to the old receiver count even with no frame before the stop.
- Without the saved `next_seq`, the first frame after the restart takes that loss from `ts_ms`, and a stop with no frame in between misses it.
- Seq holes already counted are not counted again.
- `complete` stays true, since a received `stop` ends the stream cleanly.
- rec-controller gives `tap.status` `partial` for any `frames_missing` above 0.
- A count that is absent or not an integer from 0 to 2^32 - 1 adds nothing.
- `stop.reason` is not consulted: only the counts decide.

insights.json (`insights.schemas.Insights`). Times are seconds from the start of the recording. Scores run from -1 to 1.

| Field | Value |
| --- | --- |
| `call_uuid`, `source` | as in metadata.json |
| `summary` | text, or null when the summary step failed |
| `reason` | text |
| `outcome` | `resolved`, `unresolved`, `escalated`, `abandoned` or null |
| `next_steps` | list of text |
| `caller_sentiment` | `{start, end, overall, trajectory}`; trajectory `improved`, `worsened` or `flat` |
| `caller_tone` | `{dominant, distribution: {<tone>: share}}` |
| `agent_tone` | `{dominant}` |
| `tone_text_mismatches` | `[{t, text, text_label, tone}]`: the words and the voice disagree |
| `key_moments` | `[{t, type, note}]`; type `frustration`, `escalation`, `resolution` or `confusion` |
| `turns` | `[{t, end, speaker, text, sentiment, label, tone, tone_conf}]`; speaker `caller` or `agent`, label `positive`, `neutral` or `negative`, tone_conf 0 to 1 |
| `models` | `{asr, llm, tone}`: model names |
| `processing_ms` | analysis time |
| `findings` | see below; absent or null in files analysed before findings existed |
| `judge` | see below; absent when the call was not judged |

A tone is one of the nine emotion2vec+ classes: `angry`, `disgusted`, `fearful`, `happy`, `neutral`, `other`, `sad`, `surprised`, `unknown`.

`findings` (`insights.schemas.Findings`): `{reason, outcome, next_steps, key_moments, scorecard, failed_steps, needs_review}`. Each finding has `evidence` and `quotes:[{turn,words}]`, where `turn` indexes `turns`.

It may also carry `judge` (`insights.schemas.Judge`): `{model, status:"pending"|"ok"|"failed", verdicts:[{target, verdict:"agree"|"disagree"|"unsure", why}]}`

- There are at most 64 verdicts. `why` is at most 1000 characters and is redacted.
- `model` is `JUDGE_MODEL` cut to 200 characters.
- `target` is one of:
  - `summary`, `reason`, `outcome`
  - `trajectory` (caller mood trend, offered only when the call has a caller turn)
  - `next_step:<i>`, `key_moment:<i>`, `scorecard:<i>`, where `<i>` is the position in that `findings` list (ASCII digits, no leading zeros)
- An item without a verdict was not judged. It is never counted as agreed.
- `"pending"` (the judge is still to run) and `"failed"` carry no verdicts. `"ok"` carries at least one.
- The judge never changes an analyzer value.
- A file without `judge` will not be judged: the judge was off, the call had no speech, or the file is older.

Local models only: `insights.clients.chat` refuses `OLLAMA_MODEL` and `JUDGE_MODEL` names that end in `:cloud` or `-cloud` (any case), because an Ollama cloud model would send the transcript off the host. The check is by name only.

- A refused analyzer model fails the call like any other model error.
- A refused judge model gives judge `failed`.

Judging:

- The worker sends one request to `JUDGE_MODEL`, with one retry if the reply does not match the schema. `num_predict` is set to the reply room. Then the model is unloaded (`keep_alive: 0`).
- Failed findings (null summary, reason category, outcome or scorecard answer) are not offered.
- Verdicts on targets that were not offered, or that the reply names twice, are dropped.
- The transcript and analysis must leave 512 + 200 tokens per item of the 8192-token context for the reply. A longer call is `failed` without a request, and so is a reply cut at the context or at `num_predict`.

With `JUDGE_MODEL` set (not blank) and a call with speech, insights-worker publishes twice:

1. It writes insights.json with judge `{model, status:"pending", verdicts:[]}`.
2. It sends the PUT and `insights_ready` as usual.
3. It judges.
4. It writes trace.json and insights.json again with `judge`.
5. It sends the PUT again and `insights_ready` again.

- A `disagree` on `outcome` or `trajectory` adds the review reason `judge_disagrees` to `findings.needs_review`, so only the second PUT can carry it.
- A judge error, timeout or unusable reply gives `status:"failed"`, still published twice, and changes nothing else.
- The PUT body never carries `judge`, and `pending` adds no review reason, so both PUTs differ only by `judge_disagrees`.
- With `JUDGE_MODEL` empty or unset, the worker publishes once and writes no `judge`.
- The ui shows "Judge is reviewing…" in a polite status region while `pending`, then the model note or "Judge failed".

Enable and roll back:

- Turn `JUDGE_MODEL` on only with api, worker and ui rebuilt together.
- An older ui rejects trace step `judge`.
- An older api rejects the `judge` field, `status:"pending"` and `judge_disagrees`.
- An older ui ignores a `pending` judge.
- A rollback after judged calls hides those calls' insights for the same reason.
- compose reads `${JUDGE_MODEL:-}`, so a `JUDGE_MODEL` already exported in the host shell turns the judge on too.

Redelivery (`_deliver`, at the next start or the 60 s retry) turns a stored `pending` judge into `failed`, writes insights.json (trace.json unchanged), then sends the PUT and `insights_ready`. The call is never reanalysed or rejudged. So:

- If the first publish fails, that call is not judged and is resent with judge `failed`.
- With a `pending` judge, the first publish leaves `.job` at `publish` until the second publish clears it.
- A stop or crash while judging leaves the call ready with judge `pending` until the next start. That start sends it with judge `failed`. The call is not requeued, and this does not count as a crash.
- A death during or after the second write resends what insights.json holds at the next start.
- If the second write fails, the first insights.json and its trace.json stay and are resent with judge `failed`.
- `pending` stays only while the worker is down.
- If the `.job` write before the first publish fails, `.job` stays at `writing` and the call is reanalysed at the next start.
- If the second PUT fails, the call stays ready. The judged result is resent like any unpublished one.
- Neither of these two failures sends `insights_failed`.
- A rerun of a judged call writes its new analysis with judge `pending` (or none, judge off) first, so old verdicts never sit beside new findings.

Calls too long for the model context fail analysis. The 8192-token context holds roughly 20,000 characters of transcript, and less for sentiment, which keeps 10 tokens of reply room per turn.

trace.json (`insights.schemas.Trace`): `{call_uuid, started_at, result:"ready"|"failed", records:[<one per step attempt>]}`

- A judge request is a record with `step:"judge"` and the judge model in `model`. `judge` is never in `failed_steps`.
- trace.json is written before insights.json. If that write fails, the earlier trace.json is put back (or the new one removed).
- trace-failed.json is the same object, written by any failed analysis. An earlier insights.json and trace.json stay.
- A later successful run leaves trace-failed.json in place, so compare `started_at`.
- A job that cannot load the call writes no trace.
- Traces hold transcript text: same redaction and access control as the transcript, never logged.

rtp-<caller|agent>.json (`insights.schemas.LegRtp`): `{stats: {<name>: number >= 0}, answered_s, flaws_verified: bool}`. Names are the 18 FreeSWITCH `rtp_audio_<name>` variables `in_*` (`RtpStatName`). Written only for a leg that was answered and received media.

quality.json: `{caller:<channel>, agent:<channel>, long_silences:[{t,len_s}] (max 50), long_silence_s, talk_over_count, talk_over_s}`. Channel: `{speech_s, speech_level_dbfs|null, peak_dbfs|null, noise_floor_dbfs|null, clipped_samples, clipped_share|null, flags:["no_signal"|"low_level"|"high_level"|"clipping"|"noisy"]}`.

`insights.schemas` rejects unknown fields. rec-controller truncates `caller`, `callee` and `sip_call_id` to 256 characters, and the api accepts that length.

POST jobs: `{"call_uuid":...}` -> 202.

## api internal (mTLS)
POST `/internal/events` body `{type, call_uuid, at, data}`; types and data:
`call_started{source,caller,callee,started_at}`, `utterance{turn_id,speaker:"caller"|"agent",t,end,text}`, `turn_scored{turn_id,sentiment,label,tone,tone_conf}`, `summary_updated{summary}`, `call_ended{ended_at,duration_s}`, `insights_ready{}`, `insights_failed{reason}`.

| Sender (client certificate) | May send |
| --- | --- |
| rec-controller | `call_started`, `call_ended` |
| tap-receiver | `utterance`, `turn_scored`, `summary_updated` |
| insights-worker | `insights_ready`, `insights_failed`, `PUT /internal/calls/{uuid}` |

Anything else gets 403.

- `turn_id` is an integer made from the turn's start time and channel. It is unique in a call and rises with time, but is not consecutive.
- `WS /api/live` passes the number through. The api stores it, and returns it in `live_turns`, as a string.
- Live `t` and `end` count from tap start. `insights.json` counts from the start of the recording.

rec-controller sends no `call_ended` for a leg that was never answered.

PUT `/internal/calls/{uuid}` body. api reads insights.json from storage.

| Field | Value |
| --- | --- |
| `outcome` | `resolved`, `unresolved`, `escalated`, `abandoned`, or null when the outcome step failed (unknown) |
| `overall_sentiment`, `dominant_tone`, `storage_prefix` | required |
| `summary_short` | first sentence of the summary, `""` when there is none |
| `analysis_version` | `1` (default) or `2` |
| `reason_category` | a reason category (`insights.analysis`) or null |
| `reason_evidence`, `outcome_evidence` | a finding's `evidence` or null |
| `needs_review` | list of review reasons (max 8) or null |
| `scorecard` | `{<id>: {answer, evidence}}` (max 20, id `[a-z_]{1,40}`) or null; `answer` is `yes`, `not_found`, `not_applicable` or null |
| `trajectory` | `improved`, `worsened`, `flat` or null |

The fields from `analysis_version` down are optional. The api stores every one on each PUT, so an omitted field clears the earlier value.

## api public
Served at `https://localhost:8443/api` through the ui proxy. Every route except login needs the session cookie. Requests other than GET, HEAD and OPTIONS also need an allowed `Origin` (`UI_ORIGIN`) and the `X-CSRF-Token` header.

A session ends after 15 minutes idle or 12 hours in all.

| Route | Does |
| --- | --- |
| `POST /api/auth/login` | body `{password}` (the `ui_password` secret); sets the cookie, returns `{csrf_token}`. 429 after 5 attempts a minute from one client or 30 from all |
| `GET /api/auth/session` | `{csrf_token}` |
| `POST /api/auth/logout` | 204, ends the session |
| `GET /api/dashboard` | counts, see below |
| `GET /api/calls` | list items, filters below |
| `GET /api/calls/{uuid}` | detail, see below; 404 for an unknown call |
| `GET /api/calls/{uuid}/trace` | see below |
| `GET /api/calls/{uuid}/audio` | WAV: the baseline recording, else the tap audio once processing is over. 404 while the call is in progress |
| `GET /api/scenarios` | `[{id, title, description, expected: {outcome, trajectory}}]` from `scenarios/` |
| `POST /api/scenarios/{id}/run` | `{call_uuid}`; 404 unknown scenario, 502 runner failure |
| `WS /api/live` | live events, below; closed with 1008 for a bad origin, no session, a full hub or an expired session |

`WS /api/live` sends the Event object above.

- `status`: `in_progress|processing|ready|failed`.
- List item: `{uuid,source,caller,callee,started_at,duration,status,outcome,overall_sentiment,dominant_tone,summary_short,reason_category,needs_review,analysis_version}`. The last three are null until a result is stored.
- Detail: `{call: <item>, insights: Insights|null, live_turns: [...], summary: str|null, quality: {network: {caller: LegRtp|null, agent: LegRtp|null}, audio: AudioQuality|null}}`. Each part is null when its file is missing or invalid.
- CSRF: `GET /api/auth/session` returns `{csrf_token}`. Send header `X-CSRF-Token`.
- Requests the UI makes by itself send `X-Auto-Request: 1`, which does not extend the session.

GET `/api/calls` query parameters, all optional and combined with AND. A bad value gets 422.

| Parameter | Value |
| --- | --- |
| `limit` | 1 to 200, default 50, applied after the filters |
| `source` | exact call source |
| `needs_review` | `true` or `false`; calls with no review result match neither |
| `reason` | a reason category |
| `outcome` | `resolved`, `unresolved`, `escalated`, `abandoned` |
| `day` | `yyyy-mm-dd`, UTC day of `started_at`; only calls with a sentiment score, as the day chart counts |
| `scorecard_missed` | a scorecard item id; calls where its answer is `not_found` |

GET `/api/dashboard`: `calls` counts every call, whatever its status. Every other field counts ready calls only:

```
{calls, needs_review, resolved_share, outcomes_known, average_sentiment, sentiment_calls,
 not_categorised, unknown_outcomes,
 reasons: [{key, count, unsupported}], outcomes: [{key, count, unsupported}],
 sentiment_by_day: [{day, average, calls}],
 scorecard: [{item, label, passed, missed, unsupported, rate}]}
```

| Field | Rule |
| --- | --- |
| `resolved_share` | resolved / `outcomes_known` (calls with an outcome); null when 0 |
| `average_sentiment`, `sentiment_by_day`, `reasons`, `scorecard` | `analysis_version` 2 only; the average is null when there are none |
| `not_categorised` | `analysis_version` other than 2 |
| `unknown_outcomes` | null outcome |
| `reasons` | failed reason findings left out; biggest first, as in `outcomes` |
| `scorecard` | every item, in scorecard order; `rate` is `passed / (passed + missed)` or null; `unsupported` yes answers are part of `passed` |

GET `/api/calls/{uuid}/trace` returns `{trace: Trace|null, failed_trace: Trace|null}`, 404 for an unknown call. A file that is missing or invalid is null. `failed_trace` is set only when there is no `trace` or it started later.

## scenario-runner
HTTP 8300 (mTLS, api only): POST `/run/{id}` -> `{call_uuid}`. CLI: `python -m scenario_runner render|run <id>`.

`serve` renders missing or stale audio for every scenario before it listens. A scenario added or edited later renders on its first run.

One YAML file per scenario, `scenarios/<id>.yaml` (`insights.schemas.Scenario`, unknown fields rejected):

| Field | Value |
| --- | --- |
| `id` | lowercase letters and digits joined by `-`, max 64; must equal the file name |
| `title`, `description` | text for the UI |
| `expected` | `{outcome, trajectory}`, the result the call should get; the scenario tests check it |
| `voices` | `{caller, agent}`: Piper voice names (`services/scenario_runner/scenario_runner/fetch_voices.py`) |
| `turns` | 1 to 100 of `{speaker, text, pause_after_ms}`; speaker `caller` or `agent`, text 1 to 1000 characters, pause 0 to 15000 ms (default 300) |

## FreeSWITCH channel contract
Inbound legs set channel variables `call_source` (`softphone` or `scenario:<id>`) and `record_path`. Only those legs are tapped. Recording: `/recordings/<uuid>.wav`.
rec-controller sends `bgapi audio_tap <uuid> start <TAP_URL> {"metadata":{call_source,caller,callee,sip_call_id,call_started_at}}` and `bgapi uuid_exists <uuid>`.

esl-filter (`freeswitch/esl-filter/esl_filter.py`) forwards only the exact lines the clients build:

| Client | Lines forwarded |
| --- | --- |
| rec-controller | `userauth`, its `event json ...` subscription, `bgapi audio_tap <uuid> start <TAP_URL> <canonical {"metadata":{...}} JSON>`, `bgapi uuid_exists <uuid>` |
| scenario-runner | `userauth`, `event plain CHANNEL_ANSWER BACKGROUND_JOB`, the fixed originate template (`rtp_secure_media=mandatory:AES_CM_128_HMAC_SHA1_80`, `sip_h_X-Scenario=<id>`, `&playback(<PLAYBACK_DIR>/<id>/caller.wav)`, via `kamailio:5062`), `bgapi uuid_kill <uuid>` |

- Anything else closes the connection.
- Behind esl-filter, FreeSWITCH's own ESL user allow-lists apply.
- Plain `auth` is refused.
- FreeSWITCH has no system/spawn commands.
- tap-receiver uses `call_started_at` if it is within a day of the tap's `started_at`.

`bgapi uuid_exists` with the all-zero uuid is also rec-controller's liveness probe, sent after 15 s of silence. Another 15 s of silence reconnects. Unfinished calls are swept on connect and every 60 s.

Module: mod_audio_tap, a separate repository ([SETUP.md](SETUP.md), "Run it", says where to clone it), at the commit in `freeswitch/mod_audio_tap.commit`.

- Its config takes the bearer token from `auth-bearer-file`.
- `make module-src` exports it with `git archive` from a local clone (`AUDIO_TAP_SRC`, default `../mod_audio_tap`) to `build/mod_audio_tap`, the build context `audiotap`. So no git credentials reach an image.
- The image records the id in `/usr/local/share/mod_audio_tap.commit`.
- `make base` builds the base image `localhost/freeswitch-base:1.11.4` from the same export (FreeSWITCH prefix and libwebsockets installed, with headers and pkg-config).
- `make up` and `make build` stop first when the clone or the base image is missing.

`AUDIO_TAP` decides whether the image loads the module. compose passes `${AUDIO_TAP:-off}`, so the stack runs without a live tap unless `.env` sets `AUDIO_TAP=on`. The `on` default in `freeswitch/Containerfile` applies only to a build outside compose.
