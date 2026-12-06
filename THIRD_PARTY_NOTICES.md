# Third-party notices

call-insights is Apache-2.0 (see `LICENSE`). This repo contains no third-party code. It downloads or runs the software, models and voices below. Each keeps its own licence.

## Images

This repo distributes source only. It publishes no container images. Whoever builds and publishes images takes on the obligations of everything inside them: source offers for GPL, LGPL and MPL parts, notices for permissive parts, and the Debian copyright files in `/usr/share/doc`.

## Models and voices

| Item | Licence | Use |
|---|---|---|
| emotion2vec+ base (`iic/emotion2vec_plus_base`, revision `a4a780d91424116a2d46330c045336a6f62a66a1`) | [FunASR Model Open Source License Agreement](https://github.com/modelscope/FunASR/blob/main/MODEL_LICENSE) | Downloaded at runtime into the model cache volume. Not in any image. |
| Whisper large-v3 (via whisper.cpp) | MIT | Installed by the user on the host |
| Silero VAD | MIT | Ships inside the `silero-vad` wheel |
| Llama 3.1 8B (default `OLLAMA_MODEL`) | Llama 3.1 Community License and Acceptable Use Policy | The user pulls it with Ollama. Their use is bound by the AUP. |
| gpt-oss (optional judge) | Apache-2.0 | The user pulls it with Ollama |
| Ollama | MIT | Installed by the user |
| Piper voices `kristin`, `john`, `norman` (medium) | Public domain (LibriVox recordings, per the voice cards) | Scenario audio and IVR prompts (`norman`) |
| Piper voice `joe` (medium) | CC0 (per the voice card) | Scenario audio |

### emotion2vec+

This project downloads and uses emotion2vec+ base (iic/emotion2vec_plus_base, revision a4a780d91424116a2d46330c045336a6f62a66a1), by the emotion2vec authors, released through FunASR under the FunASR Model Open Source License Agreement.

The licence says the model is provided for reference and learning purposes. Read it before any other use.

### Llama 3.1

This repo does not ship Llama weights. If you distribute Llama Materials with it, the licence requires this notice and the words "Built with Llama":

> Llama 3.1 is licensed under the Llama 3.1 Community License, Copyright © Meta Platforms, Inc. All Rights Reserved.

## Programs run separately

| Program | Licence | Use |
|---|---|---|
| [mod_audio_tap](https://github.com/iamashraf/mod_audio_tap) | MPL-2.0 | Separate repo, built into the FreeSWITCH image from the commit in `freeswitch/mod_audio_tap.commit`. See its own `THIRD_PARTY_NOTICES.md`. |
| FreeSWITCH v1.11.4 | MPL-1.1 (sofia-sip, spandsp and libsndfile are LGPL) | Built by the mod_audio_tap base build |
| Kamailio 6.0.1 | GPL-2.0-or-later | Debian package. `kamailio/kamailio.cfg` is its input file. |
| piper-tts 1.8.0 | GPL-3.0-or-later | Run as a subprocess (`python -m piper`). Never imported. |
| SIPp, socat | GPL-2.0 | Test image only |

## Python and npm packages

The full lists are `uv.lock` and `ui/package-lock.json`. Almost all packages are MIT, BSD, ISC, Apache-2.0 or PSF. These are the copyleft ones:

| Package | Licence | Note |
|---|---|---|
| certifi, tqdm, pathspec | MPL-2.0 | Used unmodified |
| soxr | LGPL-2.1-or-later | Pulled in by librosa (tone extra) |
| piper-tts | GPL-3.0-or-later | Optional extra, run as a subprocess |
| lightningcss, eslint-plugin-no-unsanitized | MPL-2.0 | npm dev tools. Not bundled. |
