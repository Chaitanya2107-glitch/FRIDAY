# FRIDAY offline voice

## Before the upgrade

1. The tray owned the desktop listen, wake, and conversation hotkeys.
2. PyAudio opened the default Windows microphone in 16 kHz mono.
3. Silero ended a push-to-talk turn after roughly 1.5 seconds of silence.
4. Locally cached Parakeet recognized completed clips, with faster-whisper as a fallback.
5. Wake detection waited for speech to end and then looked for the name in the transcript.
6. Wake-on kept the microphone open and ran repeated VAD even during silence.
7. The wake words were configurable, and the detector lacked sensitivity and cooldown controls.
8. Conversation kept the microphone open around replies and could match interruption phrases.
9. The interruption path checked transcripts about once a second and lacked acoustic cancellation.
10. Piper could synthesize sentences offline. Edge TTS remained the preferred online path.
11. T2 supplied local wording that could be reused for audible replies.
12. T1 exposed quiet, focus, and rhythm observations for a shared speech policy.
13. Desktop microphone control stopped the current session. A persistent microphone-off gate was missing.
14. The signed tailnet command and P0 approval path already existed. PWA dictation used browser recognition, and Android lacked voice capture.
15. Speaker matching, signed audio upload, and measured playback interruption still needed implementation.

## Use it

- On Windows, press **Ctrl+Alt+Space** to talk. Press it again to finish early. **Ctrl+Alt+C** starts conversation mode, and **Ctrl+Alt+M** toggles spoken replies. You can also type **mute voice** or **unmute voice**.
- Open **Settings → Voice options** to switch the laptop microphone off, choose a local Piper voice, adjust wake sensitivity or cooldown, and optionally enroll a speaker profile.
- For hands-free wake, install a model for **Hey Friday** or choose a different phrase and set `WAKE_PHRASES` to match. **Ctrl+Alt+H** enables the listener. [Model choices and local training steps](../tools/wakeword/README.md)
- On the paired PWA, hold the microphone button and release to send. On Android, tap the microphone control, speak, and tap **Send**. Both applications limit recording to 15 seconds and have a separate spoken-reply switch. A risky phone command can still prompt for the original P0 confirmation.
- During sleep, a scheduled class, exam mode, or focus, the reply appears as text on the requesting device. Explicitly urgent speech can bypass the quiet policy. Voice mute stops audible output, including urgent speech.

## Local models

Install the voice dependencies from `requirements.txt` and prepare the recognizer cache described in the wake guide. To install a Piper voice, run this once from the repo root while connected, then select it in Voice options. The voice and its configuration belong together in `memory/piper`. [Piper voice catalog](https://huggingface.co/rhasspy/piper-voices/tree/main)

```powershell
New-Item -ItemType Directory -Path 'memory/piper' -Force
venv/Scripts/python.exe -m piper.download_voices --download-dir memory/piper en_US-hfc_female-medium
```

Optional speaker verification uses the WeSpeaker ECAPA512 ONNX model. Install it once, then record the ten prompted phrases in Voice options. Enable **Match my voice before running commands** after enrollment. FRIDAY keeps the resulting embedding and discards the recording. **Delete my voice profile** removes that embedding. If verification stays on after deletion, only harmless voice questions are available while you enroll again or turn verification off. **A recording can fool voice matching.** P0 approval remains required for risky phone actions. [WeSpeaker pretrained models](https://github.com/wenet-e2e/wespeaker/blob/master/docs/pretrained.md)

```powershell
$FridayVoiceModels = New-Item -ItemType Directory -Path 'memory/voice-models' -Force
curl.exe --fail --location 'https://huggingface.co/Wespeaker/wespeaker-ecapa-tdnn512-LM/resolve/main/voxceleb_ECAPA512_LM.onnx' --output (Join-Path $FridayVoiceModels.FullName 'ecapa.onnx')
Get-FileHash -Algorithm SHA256 (Join-Path $FridayVoiceModels.FullName 'ecapa.onnx')
```

The verified model SHA-256 was `d71b85d9b48058ef68004f04f1b78acebefb9dfcf542e19b976a12a5ad1f10b0`.

The signed `POST /remote/v1/voice` handler accepts canonical 16 kHz mono PCM16 WAV from a paired device and dispatches the allowlisted `voice_command`. Raw input is released after local recognition, including on a recognition error. Optional Piper audio is returned with the text when the requester enabled it and the current state allows speech. A phone reply includes up to 18 seconds of audio and the full text. Dictated external searches, custom web addresses, and message bodies are handed back for typed entry. Ordinary voice chat uses local rules or a loopback Ollama model. Unreviewed model drafts stay in the text card. The last generated voice answer is stored locally for explicit forwarding, outside model history. The only persistent audio cache contains synthesized repeatable replies.

## Laptop measurements

Windows 11, Intel Core i7-13700HX, 24 logical CPUs. Audio was replayed in memory at the microphone frame cadence. The reply measurement includes endpoint detection, local clock dispatch, and first Piper PCM. It excludes physical input and speaker latency. Each range is three warm trials.

| Metric | Before | After |
| --- | ---: | ---: |
| End of “What time is it?” to first PCM | 2.051 s median, 2.023–2.154 s | 0.597 s median, 0.594–0.610 s |
| First sentence synthesis within that total | 274 ms median, 237–356 ms | 68 ms median, 66–82 ms |
| Wake to command capture | “Okay Friday” armed in 2.98 s and returned in 5.08 s on one replay. “Hey Friday” missed 3 of 3. | The upstream “Hey Mycroft” gate opened 82–83 ms before the end of the voiced fixture on three replays. A trained FRIDAY model is still needed for an equivalent keyword comparison. |
| Complete idle wake loop CPU, whole laptop | 3.79% over 12 seconds of paced silence | 0.168% over 12 seconds with the upstream ONNX detector |

The initial idle audit measured 6.2% before the change. The paired rerun warmed both voice stacks first and measured the complete wake loop in each build.

Recorded barge-in replay mixed two different public speakers with delays of 20, 40, and 60 ms. The playback-only signal had **0 false stops in 3 trials**. Speech in the mix triggered at **400 ms** from onset in all three trials, about 150 ms beyond the 250 ms speech target. Piper checks cancellation between roughly 20 ms writes. Zero-delay digital replay produced no false stop and interrupted at 700 ms. The microphone, laptop speaker, and headset still need room calibration. [WebRTC audio processor](https://github.com/strands-labs/pywebrtc-audio)

A signed local PWA-format request using real Parakeet and Piper returned the time and WAV audio in **0.737 s**. This measured the laptop handler with a loopback test client.

### Recognizer selection

The benchmark uses sixteen locally synthesized commands and the same sixteen with added Gaussian noise. The median clip length was 1.387 s. Times are warm whole-clip recognition, before the benefit of decoding during capture. WER is word error rate. FRIDAY defaults to bounded CPU Parakeet. Vosk decodes each frame as it arrives, and the Whisper option applies vocabulary hints from confirmed course, faculty, app, and project names. Whisper ran on CPU after its warm-up detected a missing CUDA library on this machine.

| Recognizer | Clean median | Noisy median | Clean WER | Noisy WER |
| --- | ---: | ---: | ---: | ---: |
| Parakeet int8, bounded CPU | 183 ms | 134 ms | 1.5% | 3.0% |
| Vosk small en-US | 654 ms | 763 ms | 7.6% | 13.6% |
| faster-whisper small, CPU | 1,958 ms | 1,797 ms | 1.5% | 1.5% |
| faster-whisper small with vocabulary hints, CPU | 1,784 ms | 1,982 ms | 0% | 0% |

```powershell
venv/Scripts/python.exe -B -m tools.wakeword.benchmark parakeet
venv/Scripts/python.exe -B -m tools.wakeword.benchmark vosk
venv/Scripts/python.exe -B -m tools.wakeword.benchmark faster-whisper --hints
```

### Speaker match errors

Four public Mini LibriSpeech readers were evaluated at cosine threshold **0.52**. Enrollment used each reader’s first ten eligible utterances. Each of the next twelve utterances was scored against all four profiles. The windows start at the beginning of each recording and may contain leading silence. The same three window lengths were evaluated independently. These rates describe this corpus and microphone channel. [Mini LibriSpeech, CC BY 4.0](https://openslr.org/31/)

| Window | False reject rate | False accept rate |
| --- | ---: | ---: |
| 1 s | 30/48 (62.5%) | 0/144 (0%) |
| 2 s | 1/48 (2.08%) | 0/144 (0%) |
| Up to 5 s | 1/48 (2.08%) | 0/144 (0%) |

The three recorded FLAC fixtures in `tests/fixtures/voice` are from Mini LibriSpeech dev-clean-2, reader IDs 3000 and 7850. The fixture suite checks speech endpoints, echo versus interruption, and matching across separate recordings. Point `FRIDAY_ECAPA_FIXTURE_MODEL` at the locally installed ECAPA file and `FRIDAY_WAKE_FIXTURES` at the upstream openWakeWord test assets to include both real-model tests.

## Test results

The full Python rerun finished with 7,801 passed, 9 failed and 13 skipped. Five failed cases passed when rerun against the updated working files. The other four reproduced on the baseline at `fd5ac0f`. Two cover typed joke replies, one covers forgetting Spotify preferences, and one covers deleting a WhatsApp contact alias. A focused run of 145 tests passed against the final voice implementation, including the recorded wake, barge-in, and speaker tests.

The Island JavaScript suite passed all 49 tests, and both the Island and remote web bundles built. The Rust suite passed 15 tests with one installed-app check ignored. Android passed all 33 JVM tests and built a debug APK. The Android lint run reported zero errors.

## Files changed

- Voice engine and policies under `services/voice` in `audio.py`, `conversation_input.py`, `keyword.py`, `local_replies.py`, `options.py`, `recorder.py`, `speaker.py`, `stt.py`, `tts.py`, `voice_commands.py`, and `wake.py`.
- Desktop/API wiring in `interfaces/api/routes/{customization,voice}.py`, `interfaces/popup/{app,win32}.py`, `interfaces/settings/{app,client,voice}.py`, and `interfaces/tray/{app,backend,tray}.py`. Shared behavior in `core/config.py`, `providers/{policy,failover}.py`, `services/automation/actions.py`, `services/body_state.py`, `services/memory/sqlite_memory.py`, `services/mind/cognition.py`, `services/search/web_search.py`, and `services/telegram/commands.py`.
- Island mic gating in `island/src-tauri/src/{friday_commands,startup}.rs`. Phone bridge in `services/remote/{commands,routes,voice}.py`. PWA changes in `island/remote/{app.mjs,index.html,style.css,voice.mjs}` and the served bundle in `island/remote-dist/{app.js,index.html,style.css,sw.js}`.
- Android changes in `android/README.md`, `app/src/main/AndroidManifest.xml`, `MainActivity.kt`, `Settings.kt`, `VoiceControls.kt`, `MainActivityStartupTest.kt`, `VoiceClipTest.kt`, `BatchSender.kt`, and `CoreTest.kt`.
- Coverage in `tests/{conftest,test_browser_api,test_caches,test_cognition,test_conversation_input,test_desktop_integration,test_offline_voice_fixtures,test_screen_vision,test_screen_watch_routes,test_telegram_answers,test_telegram_messages,test_tts,test_voice,test_voice_commands,test_voice_models,test_wake}.py`, `tests/command_action_examples.json`, `tests/remote/{test_pwa_browser,test_voice_transport}.py`, `tests/fixtures/voice/*.flac`, and `island/tests/remote-queue.test.ts`.
- Model setup and benchmarks in `.env.example`, `requirements.txt`, `tools/wakeword/{README.md,benchmark.py}`, and this report.

## Remaining verification

Train or install a FRIDAY-specific wake model and measure its recall and false wakes in the room. Check interruption timing on the physical laptop speakers and headset, and test capture and playback on the paired phone. Experimental phone wake is outside this build, so there is no background wake battery measurement.
