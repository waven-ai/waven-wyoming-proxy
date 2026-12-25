# Changelog — Waven Wyoming Proxy

## 0.6.0

- Long replies start sooner. The add-on speaks the first sentence while the rest
  is still being generated. Needs Home Assistant 2025.7 or later; older versions
  work as before.
- For text in Latin letters, Chatterbox and cloned voices now speak the language
  set in `stt_language`. Other scripts are still recognised automatically.
  Home Assistant does not tell the add-on which language a reply is in, so they
  read everything written in Latin letters as English.

## 0.5.0

- New `speech_speed` option (`WAVEN_SPEECH_SPEED` for plain Docker), from 0.5
  (slower) to 2 (faster). It applies to stock and cloned voices. The default of
  1 sounds the same as before.
- Choose the speech model by voice. Home Assistant's voice list now offers
  Chatterbox's built-in voice, which sounds more natural but is slower than the
  Kokoro stock voices, and your own cloned voices. Before, a clone could only be
  set as `default_voice`.
- The speech-to-text option is now `stt_engine`: `auto`, `parakeet` or `cohere`.
  Voxtral is gone from the list. It replaces `stt_model`, whose saved value is
  not carried over, so set it again if you had changed it from `auto`. Plain
  Docker setups keep using `WAVEN_STT_MODEL`.

## 0.4.0

- Waven's multilingual speech-to-text model is now Cohere Transcribe.
  Wyoming advertises its 14 languages: en, de, es, fr, it, nl, pt, ar, el, ja,
  ko, pl, vi, zh. Hindi is no longer advertised for speech-to-text; it is
  still a text-to-speech language.
- The `stt_model` option accepts `cohere`. A saved `voxtral` stays valid, so
  the add-on still starts, and means the same model.
- An `stt_language` of `hi` is still sent as is. Waven then transcribes
  without a language hint and the result is unlikely to be usable, so pick
  another language.

## 0.3.1

- Wyoming now advertises Dutch (`nl`) and Hindi (`hi`) alongside the six
  other Voxtral speech-to-text languages.
- Buffered speech-to-text reserves the recorded duration before transcription.
  With a one-minute cap, only one of two overlapping 40-second recordings can
  be transcribed. Text-to-speech reserves an estimate based on text length.
  The finished clip counts at its actual duration even if the client
  disconnects before playback. A longer clip can take usage over the cap.
- The terms-not-accepted log line now says both speech-to-text and
  text-to-speech are blocked. It used to say speech-to-text was unaffected.

- **Supervisor discovery.** The add-on now declares `discovery: [wyoming]` and,
  once its server is listening, announces `tcp://<add-on hostname>:10300` to
  the Supervisor, as the official Wyoming add-ons do. Home Assistant shows a
  **Wyoming Protocol** card under *Settings → Devices & Services → Discovered*
  that connects over the internal add-on network. Plain `docker run` installs
  are unaffected (there is no Supervisor to announce to).
- **Security note: the host port is unauthenticated.** The `10300/tcp` host
  mapping is unchanged and still on by default, but the Wyoming protocol has no
  authentication, so anyone on your LAN who can reach `<host IP>:10300` can use
  your Waven account's minutes.

### Migration

Nothing breaks on update. To close the LAN port:

1. If your existing Wyoming Protocol entry points at `<host IP>:10300`, add the
   discovered entry (or a manual one with the add-on's hostname and port
   `10300`), move your Assist pipeline to its STT/TTS entities, then delete the
   old entry.
2. In the add-on's **Configuration** tab → **Network**, clear the host port for
   `10300/tcp` and save, then restart the add-on.

Keep the mapping only if a Wyoming client outside Home Assistant (Rhasspy,
another machine) connects to this add-on, and restrict that port at your
firewall.

## 0.2.0 — required update

**Install this release if you use a cloned voice.** The Waven server retired
OmniVoice, the engine earlier versions used for `gallery:<voice_id>` voices,
and now refuses it with HTTP 400 `model_retired`. On 0.1.1, a cloned
`default_voice` (or a `gallery:` voice picked in Home Assistant) produces
silence; stock `kokoro:` voices and speech-to-text are unaffected.

- Cloned voices now synthesise with **Chatterbox** (`model=chatterbox`). No
  configuration change is needed.
- A cloned voice now sends Home Assistant's requested language when Chatterbox
  supports it (23 languages; Norwegian `nb`/`nn` map to `no`), otherwise
  `Auto`. Stock voices keep sending `Auto`.
- A `model_retired` refusal is logged as its own error telling you to update
  the add-on.

## 0.1.1

- First public release (2026-09-01).
