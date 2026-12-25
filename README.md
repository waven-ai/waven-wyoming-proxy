# Waven Wyoming Proxy

A standalone [Wyoming protocol](https://github.com/rhasspy/wyoming) server that
fronts Waven's hosted STT + TTS API. Home Assistant connects to it through the
built-in **Wyoming** integration — no custom integration code runs inside HA.

This is the privacy-minded / clean-process-boundary path (the custom
integration in `custom_components/waven` (the [home-assistant-waven](https://github.com/waven-ai/home-assistant-waven/tree/main/custom_components/waven) repo) is the five-click HACS path most
people want). It also works for any Wyoming client — Rhasspy, homemade
satellites — not just Home Assistant.

## What stays local

Wake word, voice activity detection, and intent matching never reach this
process. It only ever sees the **post-wake utterance** (which it transcribes)
and the **response text** (which it synthesises). One endpoint advertises both
an ASR program and a TTS program.

## Run it

### As a Home Assistant add-on

1. **Settings → Add-ons → Add-on Store → ⋮ → Repositories**, paste
   `https://github.com/waven-ai/waven-wyoming-proxy`, and **Add**. That repo is
   a [Home Assistant add-on repository](https://developers.home-assistant.io/docs/add-ons/repository)
   (`repository.yaml` at the root, the add-on in `waven-wyoming-proxy/`), so
   **Waven Wyoming Proxy** appears in the store as soon as it is added.
2. Install it. Supervisor pulls the prebuilt image (`aarch64` and `amd64`),
   so there is no long local build — an emulated build on a Raspberry Pi is
   painfully slow.
3. In the add-on **Configuration** tab, paste your `wvn_...` API key and pick a
   default voice. Start the add-on.
4. **Settings → Devices & Services**: from 0.3.1 the add-on announces itself
   to Home Assistant, so a **Wyoming Protocol** card appears under
   *Discovered* — click **Configure**. It connects over Home Assistant's
   internal add-on network. (If no card appears, add **Wyoming Protocol**
   manually with the add-on's hostname, shown on its **Info** tab, and port
   `10300`.) HA picks up both the STT and TTS services; select them in your
   Assist pipeline.

> **Network exposure.** The add-on also maps port `10300` on the **host**, and
> the Wyoming protocol has **no authentication**: any device on your LAN that
> can reach `<host IP>:10300` can transcribe and synthesize on your Waven
> account and spend its minutes (the daily cap still applies). Home Assistant
> does not need that mapping when it connects through discovery or by the
> add-on's hostname. Unless a Wyoming client *outside* Home Assistant (Rhasspy,
> another machine) talks to this add-on, open the add-on's **Configuration**
> tab → **Network**, clear the host port for `10300/tcp`, and save. The mapping
> is still on by default only so that installs set up before 0.3.1 against
> `<host IP>:10300` keep working; see [`CHANGELOG.md`](./waven-wyoming-proxy/CHANGELOG.md).

**Manual install (fallback).** If you would rather not add a repository, or you
are running your own fork, copy the `waven-wyoming-proxy/` directory into your
Home Assistant `/addons` share (that share is itself an add-on repository — one
directory per add-on), then **Reload** the add-on store: it shows up under
*Local add-ons*. Steps 3 and 4 are unchanged.

### As a plain Docker container

```bash
docker run -d --name waven-wyoming -p 10300:10300 \
  -e TZ=Europe/Paris \
  -e WAVEN_API_KEY=wvn_your_key_here \
  -e WAVEN_DEFAULT_VOICE=kokoro:af_heart \
  -e WAVEN_DAILY_CAP_MINUTES=30 \
  -v waven-wyoming-data:/data \
  ghcr.io/waven-ai/waven-wyoming-proxy:0.6.0
```

Then add it in HA via **Wyoming Protocol** (host = the Docker host IP, port
`10300`). There is no Supervisor here, so nothing is discovered automatically.

The same warning applies: `-p 10300:10300` publishes an **unauthenticated**
endpoint on every interface of the Docker host. Bind it to the one address
Home Assistant uses (for example `-p 192.168.1.20:10300:10300`) or firewall it
to that client.

Two notes for the plain-Docker path that the add-on handles for you:

- **`TZ`.** The daily cap resets at the container's *local* midnight. The
  Supervisor injects the household's timezone into an add-on; a bare container
  defaults to **UTC**, so without `-e TZ=...` the reset lands at a surprising
  hour for anyone not on UTC.
- **`/data`.** The cap counter is persisted to `/data/waven_cap.json`. Without
  a volume, every restart re-arms a cap the household may already have spent.

The image runs the proxy as an unprivileged `waven` user (it starts as root
only long enough to take ownership of the runtime-mounted `/data`, then
`exec`s via `gosu`).

## Configuration

See [`config.yaml.example`](./waven-wyoming-proxy/config.yaml.example) for every option and its
`WAVEN_*` environment-variable equivalent. The essentials:

| Option | Default | Meaning |
|---|---|---|
| `api_key` | — | Your Waven API key (`wvn_…`). Required. |
| `host` | `https://api.waven.ai` | Region edge. |
| `stt_engine` | `auto` | Speech-to-text model: `auto`, `parakeet` (English) or `cohere` (multilingual). Called `stt_model` before 0.5.0. |
| `default_voice` | `kokoro:af_heart` | The voice used when Home Assistant names none: `kokoro:<id>`, `chatterbox:default` or `gallery:<voice_id>`. See [Choosing a voice model](#choosing-a-voice-model). |
| `speech_speed` | `1.0` | How fast every voice speaks, from `0.5` (slower) to `2` (faster). Restart the add-on to apply a change. |
| `daily_cap_minutes` | `30` | Daily voice cap in minutes (0 = unlimited). When hit, voice goes quiet: new spoken responses are refused, and speech-to-text returns an empty transcript. Automations keep running. Warns in the log at 80% and 100%, and the counter is persisted to `/data/waven_cap.json` so a restart doesn't re-arm a cap you already spent. Buffered STT reserves the recorded duration. TTS reserves an estimate, so a longer clip can take usage over the cap, and a reply that has started is allowed to finish. |
| `retain_audio` | `true` | `false` sends a retention opt-out header on every request, which the backend enforces: each synthesized clip is deleted from Waven's servers as soon as the proxy has downloaded it, and a clip that is never downloaded is removed by the hourly server-side cleanup (worst case a little over an hour). Because the clip is gone after that first download, a response whose download is interrupted is lost rather than kept. `true` keeps clips in Waven's standard 72-hour output cache. Speech-to-text audio is not kept once processing ends, either way. Temporary files made while it is processed are normally deleted when processing finishes. See [Retention](#retention) below. |

### Choosing a voice model

The voice you pick decides the model. Choose it in Home Assistant under
**Settings → Voice assistants → your assistant → Text-to-speech → Voice**.

| Voice | Model | Good for |
|---|---|---|
| Any stock voice (`kokoro:<id>`) | Kokoro | Quick replies: about 0.3 s for a short sentence. |
| **Chatterbox — natural, slower** (`chatterbox:default`) | Chatterbox | A more expressive voice: about 1.4 s for a short sentence. |
| **Clone: …** (`gallery:<voice_id>`) | Chatterbox | Your own cloned voices, at the same slower pace. |

Those times are the model alone; add your network. With Home Assistant 2025.7
or later, a long reply starts after its first sentence rather than when all of it
is ready. In text written in Latin letters, Chatterbox and cloned voices speak
the language in `stt_language`; other scripts are recognised automatically.

The add-on reads your clones when it starts. After making a new one, restart the add-on, then reload the
Wyoming integration. The API key needs permission to read voices; without it
the clones are missing from the list and the add-on log says so.

**Cloned voices need 0.2.0 or later.** `gallery:` voices synthesise with
Chatterbox. The Waven server retired OmniVoice, the engine 0.1.1 used, and
refuses it with HTTP 400 `model_retired` — on 0.1.1 a cloned voice is silent
and the log says to update. Stock `kokoro:` voices are unaffected. See
[`CHANGELOG.md`](./waven-wyoming-proxy/CHANGELOG.md).

**Utterance ceiling.** One buffered utterance is capped at
`WAVEN_MAX_UTTERANCE_SECONDS` (default 600 s ≈ 19 MB at 16 kHz/16-bit/mono).
Nothing in the Wyoming protocol guarantees an `AudioStop` — a satellite that
dies mid-stream, or a stuck microphone with VAD disabled, just keeps sending
audio — so past the ceiling the proxy transcribes what it has, answers the
client, and ignores the rest of the stream rather than growing until the OS
kills the add-on.

**Audio format.** The proxy always speaks **WAV**: it asks `/api/v1/generate`
for WAV and decodes the response into the raw PCM frames the Wyoming protocol
streams, so no other container would parse. There is no format option; a
leftover `tts_format` / `WAVEN_TTS_FORMAT` is accepted and ignored, with a
warning in the log.

### Retention

With `retain_audio: false` the proxy stamps `X-Waven-Retain-Audio: false` on
all three of its calls (batch STT, `POST /generate`, the audio `GET`). The
backend enforces it on `POST /api/v1/generate`, the only TTS endpoint this
proxy calls:

- The synthesized clip is deleted from Waven's servers right after the proxy's
  single, complete `GET` of it. A ranged/partial read would not delete a clip —
  only a complete download does — and this proxy always does a complete one. A
  download that dies mid-transfer still deletes the clip, so that utterance is
  lost (the proxy does not retry the fetch; Home Assistant receives an empty
  clip and stays silent for that response).
- A clip that is never downloaded is removed by the hourly server-side cleanup
  sweep: `NO_RETAIN_AUDIO_TTL_MINUTES` (10) + the `AUDIO_CLEANUP_MIN_INTERVAL_SECONDS`
  (3600) minimum gap between sweeps + one `CLEANUP_INTERVAL_SECONDS` (300) tick
  ≈ 75 minutes worst case at the defaults; a sweep that stops running entirely
  is alerted on at 2 h (`CleanupWedged`).
- With `retain_audio: true` (the default) clips follow Waven's standard
  `AUDIO_TTL_HOURS` (72 h) output cache.
- The utterance audio this proxy sends for STT (`POST /api/v1/stt/transcribe`)
  is not kept server-side once processing ends, and it never enters the output
  cache. While it is processed, the recognizer can write it to a temporary
  file. That file is normally deleted when processing finishes; a crash, a
  stuck decode or a failed cleanup can leave one behind. (Waven's *async* STT job
  endpoint, which this proxy never calls, spools uploads on disk; it honours
  the header too, expiring a flagged upload after 600 s by default.)
- Gallery-voice reference audio is user-managed persistent storage and is not
  affected — delete the voice in the Waven dashboard to remove it.

## Notes vs. the custom integration

The Wyoming protocol's STT path delivers a **single final transcript** to the
client (no streaming partials), so this proxy uses Waven's **batch**
`/api/v1/stt/transcribe` endpoint rather than the streaming WebSocket. If you
want streaming partials and the richest voice-routing options, use the custom
integration instead. The streaming-partial latency advantage is most visible in
the integration; the proxy trades a little latency for a clean process boundary.

### Shared code with the integration (follow-up)

`proxy.py` is a deliberate fork of a few things the custom integration also
owns: the voice-value routing (`custom_components/waven/routing.py`), the daily
cap (`quota.py`), and the curated Kokoro voice list plus the source/retention
header constants (`const.py`). The duplication is a packaging constraint — the
add-on image builds from this directory alone and must not import
`custom_components` — but it is a real drift hazard, and the forks *had* already
drifted (case-sensitive voice routing, a cap with no persistence or
notifications, five missing voices).

`tests/test_proxy_parity.py` now pins the two implementations together: it
imports the integration's modules and asserts the same inputs produce the same
routing tuples and the same voice ids. That catches drift but does not remove
it. **The follow-up is a build step that vendors the shared pure modules into
this directory at image-build time** (they are already HA-free by design), so
there is one implementation instead of two. Out of scope here; until it lands,
any change to routing, the cap, or the voice list must be made in both places
and the parity test kept green.

> **Both** the batch STT and TTS endpoints require the Waven account to have
> accepted the current Terms of Service and Privacy Policy (HTTP 428 otherwise).
> Accept them once in the dashboard before using the add-on; failures are logged
> by the proxy.

## Publishing (maintainers)

The full release flow is in the
[integration repository's README](https://github.com/waven-ai/home-assistant-waven#publishing-maintainers)
▸ *Publishing (maintainers)*. One step there is easy to miss and breaks every install:
**after the first image push, flip the GHCR package to public.** Packages
created by a GitHub Actions push default to **private**, and both ways of
running this add-on — the Home Assistant Supervisor and the `docker run` above
— pull **anonymously**. Until it is public, a household's install fails with an
opaque registry error (a `denied` / `manifest unknown` that names no permission
problem) even though the image exists. Fix it once on the package page →
**Package settings → Danger Zone → Change visibility → Public**, before
advertising the version; later pushes keep the setting.
