# Call Insights

**Two AI agents review your phone calls. One analyzes, one judges.** Everything runs on your Mac, so no audio or transcript leaves it.

![Whisper and emotion2vec+ feed an analyzer LLM whose output is checked and retried once, then a judge LLM reviews the report and flags disagreements for a human](docs/images/agents.png)

## Why it is worth a look

- **Show your evidence:** the code checks the analyzer's quotes against the transcript. A bad quote gets one retry, then an `unsupported` mark.
- **A second opinion:** a different model marks each finding `agree`, `disagree` or `unsure`. It never edits the analyzer's answer.
- **Humans decide:** a `disagree` on outcome or caller mood flags the call for review.
- **Open the box:** every post-call prompt and reply is saved in a trace.
- **Measured:** on 12 made-up calls the judge caught 14 of 14 planted errors, with 1 false alarm in 107 items. A small test, not proof on real calls.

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
