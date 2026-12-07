# Call Insights

Call Insights uses two AI agents on your phone calls. The first writes a report on each call. The second checks that report.

Both run on your Mac, so audio and transcripts stay there.

![Whisper and emotion2vec+ feed an analyzer LLM whose output is checked and retried once, then a judge LLM reviews the report and flags disagreements for a human](docs/images/agents.png)

## How the report is checked

1. The first model, the analyzer, writes the report and quotes the call to support its findings.
2. The code looks for each quote in the transcript. If one is missing, the analyzer gets one more try. If it still fails, the finding is marked `unsupported`.
3. A second model, the judge, marks each finding `agree`, `disagree` or `unsure`. It does not change the report.
4. If the judge disagrees about how the call ended or how the caller's mood changed, the call is flagged for a person to review.

After the call, every prompt and reply is saved, so you can see why a model said what it did.

To test the judge, we put 14 mistakes into reports on 12 made-up calls. It found all 14. It also wrongly disagreed with 1 of the 107 correct findings.

This is a small test and says little about real calls.

## Four models, one call

| Model | Job |
| --- | --- |
| Whisper large-v3-turbo | Speech to text |
| emotion2vec+ | Tone of voice |
| `llama3.1:8b` | Analyzer: live sentiment and summary, then reason, outcome, next steps, key moments and scorecard |
| `gpt-oss:20b` or another | Judge (off by default) |

An agent here is a model with one role, its own prompt and checks on its output. The steps run in a fixed order, without planning or tools.

## Try it

[Setup guide](docs/SETUP.md): install, run a scripted call and see the report. To turn on the judge, set `JUDGE_MODEL` in `.env`.

This is an experiment, built and tested on one Mac. Softphone calls do not work yet (no audio). Scripted calls do.

## Security

Running the stack opens ports 5061 and 16384-16484/udp to your LAN and asks you to trust a local certificate authority. Read [the security notes](docs/OPERATIONS.md#security) first.

## Licence

Apache-2.0. See [LICENSE](LICENSE), [NOTICE](NOTICE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). The module, model weights and voices have their own licences.
