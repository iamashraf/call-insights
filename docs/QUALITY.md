# Call quality

The call view's "Call quality" panel shows what the network delivered on each leg and how the recorded audio sounds on each channel.

It has no overall score. The panel shows each measure with its unit, and a flag names the threshold it crossed. Missing data reads "unavailable", never 0.

## Where the data comes from

| Part | Written by | File in the call folder | When |
| --- | --- | --- | --- |
| Network, caller leg | rec-controller | `rtp-caller.json` | caller leg's `CHANNEL_HANGUP_COMPLETE` |
| Network, agent leg | rec-controller | `rtp-agent.json` | agent leg's `CHANNEL_HANGUP_COMPLETE` |
| Audio | insights-worker | `quality.json` | post-call job, beside the analysis |

The api returns all three in the call detail as `quality: {network: {caller, agent}, audio}`. Each is `null` when its file is missing or invalid.

## Network measures (per leg)

FreeSWITCH sets `rtp_audio_in_*` channel variables just before `CHANNEL_HANGUP_COMPLETE` (v1.11.4 `src/switch_core_media.c` `set_stats`, computed in `src/switch_rtp.c`). "In" means the media FreeSWITCH received from that party. The agent leg is the bridged outbound leg whose `originator` variable is the caller leg.

All 18 variables are stored. The panel shows these six as FreeSWITCH reports them, with no thresholds:

| Shown as | Variable | Meaning |
| --- | --- | --- |
| Packets received | `in_media_packet_count` | RTP media packets |
| Lost or late packets | `in_flaw_total` | sequence gaps, packets flushed to catch up, read timeouts, plus a penalty for each run of consecutive flaws |
| FreeSWITCH loss estimate | `in_jitter_loss_rate` | not lost / received. `burstr_calculate` divides a burst-weighted sum (each loss run's packet count times the run's position in a streak) by packets received. Printed with two decimals and recomputed every 5 s. Shown as reported; 0.00 makes no claim of no loss |
| Jitter variance, largest | `in_jitter_max_variance` | largest value of the running variance of packet arrival intervals, ms² |
| Mean packet interval | `in_mean_interval` | ms; about 20 for 20 ms packets |
| FreeSWITCH MOS estimate | `in_mos` | `1 + 0.035R + 0.000007R(R-60)(100-R)`, where R is the percent of packets without a flaw. FreeSWITCH's own formula, not the ITU-T E-model |

### Unverified flaws, loss and MOS

A broken stream can read "0 flaws, MOS 4.5" (v1.11.4 `switch_rtp.c`):
- `do_mos` resets flaws to 0 when they exceed the packets it counted.
- R, MOS and the loss estimate keep their defaults (100, 4.5, 0) until `check_jitter` runs. It skips the first 10 packets, and pauses and DTMF reset it.

rec-controller writes `flaws_verified` with each leg. When flaws are 0 and the quality percentage is 100, it requires `in_media_packet_count × in_mean_interval` to cover at least 90% of the leg's answered time.

If the check fails, or a value is missing, the panel shows "unverified" for flaws, loss estimate and MOS. Hold or silence suppression lowers the packet count, so such calls read "unverified" too.

A leg's stats are unavailable when:
- the leg was never answered. It writes no file, so an unanswered call gets no call folder.
- it received no media (`in_media_packet_count` is 0 or absent).
- the call has no agent leg. Scenario calls are answered by FreeSWITCH itself.
- rec-controller restarted during the call. The agent leg's call folder is then unknown.

Values that are not plain ASCII decimals are dropped. The api accepts only the 18 names, as non-negative finite numbers.

## Audio measures (per channel)

insights-worker reads the baseline recording at its own sample rate (left = caller, right = agent). It splits each channel into 20 ms frames and uses energy only. Levels are in dBFS, where 0 dBFS is the RMS of a full-scale square wave (the dBov reference).

| Measure | How | Flag | Threshold and why |
| --- | --- | --- | --- |
| Noise floor | 10th percentile of frame levels; digital silence clamps to -100 | `noisy` | above -50 dBFS, which is less than 24 dB below nominal speech |
| Speech frame | at least -50 dBFS and at least 10 dB above the noise floor | | |
| Speech level | mean power of speech frames | `low_level`, `high_level` | below -36 or above -16 dBFS: 10 dB either side of the -26 dBov nominal speech level |
| Peak level | largest absolute sample | | |
| Clipping | samples in runs of 3 or more at or beyond ±32000 with one sign, as a share of speech samples | `clipping` | over 0.1%. 32000 sits below the G.711 decode ceilings (µ-law 32124, A-law 32256); single samples at the ceiling are normal peaks |
| Speech time | count of speech frames × 20 ms | | |

A channel whose samples are all zero gets the flag `no_signal`, and all its measures are `null`.

## Call measures

| Measure | Definition |
| --- | --- |
| Long silence | neither channel has speech for 5 s or more. Start times of the first 50 are listed |
| Talk-over | both channels have speech for 1 s or more. Shorter overlaps are backchannels ("mhm") |

Pauses shorter than 0.3 s inside speech do not end it. When either channel has no signal, both measures read "unavailable": silence on a dead channel says nothing about the call.

The thresholds are starting points taken from the references above, not values tuned on calls from this system. They are constants at the top of `services/insights_worker/insights_worker/quality.py`. The UI's flag labels repeat them.

## Known limits

- The agent channel also carries IVR prompts, the ringback tone and hold music. These count as speech.
- Echo of one party on the other channel can count as talk-over.
- A continuous sound with no pauses reads as the noise floor, not as speech.
- The measures describe the decoded audio FreeSWITCH recorded, not what each phone played.

## Failure handling

- The audio measures run in their own task. A failure is logged and `quality.json` is not written. The analysis goes on.
- Publishing the analysis waits at most 2 s for the measures. They normally finish long before transcription.
- `quality.json` is written even when the analysis fails.
- The api reads each file on its own, and the UI turns invalid quality data into "unavailable" without losing the rest of the call.
