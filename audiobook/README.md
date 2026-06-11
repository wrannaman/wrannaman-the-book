# Wrannaman — Multi-Voice Audiobook

A full-cast audiobook of the novel, generated with ElevenLabs. A dedicated
narrator reads the prose; every character speaks in their own voice; the
wounded AI **Wran** gets an ethereal, detuned treatment; intercoms and PA
systems are band-limited like real comms. Output is a chaptered `.m4b`
(Apple Books / Audible-style) with cover art and metadata.

## How it works

```
scripts/*.json   one file per chapter, every line attributed to a speaker
casting.json     speaker -> ElevenLabs voice + voice settings + FX preset
book.json        chapter order, titles, metadata, cover text
build_audiobook.py   TTS -> per-segment FX -> per-chapter -> Wrannaman.m4b
```

Each text segment is synthesized once and cached in `build/cache/` keyed by
content+voice+settings, so re-runs are cheap and a failed run resumes for free.

## Quick start

```bash
cd audiobook

# 1. Free preview — no API key, nothing billed. Shows cost + cast line counts.
python3 build_audiobook.py --dry-run

# 2. Set your key (it is tied to YOUR account and credits)
export ELEVENLABS_API_KEY=sk_xxx          # or: echo 'ELEVENLABS_API_KEY=sk_xxx' > .env

# 3. Confirm every cast voice resolves on your account
python3 build_audiobook.py --check-voices

# 4. Try one chapter first to sanity-check the cast
python3 build_audiobook.py --chapters prelude,0.1.0

# 5. Full build -> build/Wrannaman.m4b
python3 build_audiobook.py
```

## Cost

ElevenLabs bills per character of input text. This script is **~241,000
characters** (~1,800 segments, ~20 chapters + epigraph). On `eleven_multilingual_v2`
that is ~241,000 credits. Map that to your plan before running; `--dry-run`
prints the exact character count and an editable `--rate` estimate. Use
`--model eleven_turbo_v2_5` to halve credit cost at slightly lower fidelity.

## Useful flags

| Flag | Effect |
|---|---|
| `--dry-run` | No API calls. Cost estimate + per-character line counts. |
| `--check-voices` | Show how each cast voice resolves on your account. |
| `--chapters a,b` | Build only these chapter ids (e.g. `prelude,0.1.0`). |
| `--skip-synth` | Re-assemble the `.m4b` from cache without calling the API. |
| `--no-titles` | Don't speak "Chapter One" before each chapter. |
| `--model X` | Override TTS model (default `eleven_multilingual_v2`). |
| `--concurrency N` | Parallel TTS requests (default 3). |
| `--rate R` | USD/char used only for the printed estimate. |

## Tuning the production

- **Recast a character:** edit its entry in `casting.json` (`voice_id` /
  `voice_name`, plus `stability` / `style` / `speed`). Only that voice's
  cached segments regenerate on the next run.
- **Fix an attributed line:** edit the relevant `scripts/<chapter>.json`
  segment. Speaker keys must match `casting.json` keys.
- **Voice resolution is resilient:** the builder tries `voice_id`, then the
  named voice on your account, then the `default` voice — so a build never
  hard-fails on one missing voice.
- **FX presets** live in `FX_PRESETS` in `build_audiobook.py`
  (`wran`, `comms`, `pa`, `mythic`). Tweak the ffmpeg filter strings to taste.

`build/` and `.env` are git-ignored — nothing generated or secret is committed.
