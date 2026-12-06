# Call Insights
- **Agent**: the human who takes the call (extension 2000). _Avoid_: using it for the AI.
- **Analyzer**: the AI pipeline that listens and produces insights. It never speaks. _Avoid_: AI agent, bot.
- **Caller**: the person who placed the call.
- **Scenario call**: a call generated from a script. **Softphone call**: a call a person dialled. These are sources. _Avoid_: live call.
- **In progress**: a call that has not ended. This is a status.
- **Sentiment**: judged from the words. **Tone**: judged from the voice.
- **Baseline recording**: the switch's own stereo recording. **Tap audio**: the streamed copy.
- **Judge**: an optional second local model that reviews the analysis (`JUDGE_MODEL`). It never changes it.
- **Host proxy**: nginx on the Mac at 127.0.0.1:9443, the TLS front for Ollama and whisper-server.
