#!/usr/bin/env python3
"""
Wrannaman multi-voice audiobook builder.

Pipeline:  scripts/*.json  ->  ElevenLabs TTS (per speaker voice)  ->
           per-segment FX  ->  per-chapter audio  ->  single .m4b
           with chapter markers, metadata and cover art.

Nothing is spent until you run a real build. Start with:
    python3 build_audiobook.py --dry-run        # cost + cast report, no API
    python3 build_audiobook.py --check-voices   # verify voices resolve on your account
    python3 build_audiobook.py                  # full build (needs ELEVENLABS_API_KEY)

Env: ELEVENLABS_API_KEY  (or put it in audiobook/.env as ELEVENLABS_API_KEY=...)
"""

import argparse
import concurrent.futures as futures
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCRIPTS = ROOT / "scripts"
BUILD = ROOT / "build"
CACHE = BUILD / "cache"          # synthesized raw segments (resume-safe)
SEG = BUILD / "segments"         # post-FX segments
CH = BUILD / "chapters"          # per-chapter m4a
API = "https://api.elevenlabs.io/v1"
AAC_BR = "256k"   # final/chapter AAC bitrate (transparent for speech)
MP3_BR = "256k"   # intermediate mp3 (FX / silence) bitrate

# ffmpeg audio-filter presets referenced by casting.json "fx"
FX_PRESETS = {
    # Wran: a wounded god speaking through roots — detuned shimmer + long tail
    "wran": "asetrate=44100*0.97,aresample=44100,atempo=1.0309,"
            "chorus=0.6:0.9:50|60|65:0.4|0.32|0.3:0.25|0.4|0.3:2|2.3|1.3,"
            "aecho=0.8:0.9:55|110:0.35|0.2,highpass=f=90,lowpass=f=9000",
    # comms / intercom: bandlimited radio
    "comms": "highpass=f=350,lowpass=f=3200,acompressor=threshold=0.1:ratio=4,volume=1.5",
    # PA announcer: slap reverb + slight band limit
    "pa": "highpass=f=200,lowpass=f=6000,aecho=0.8:0.7:40:0.25,volume=1.2",
    # epigraph: mythic cathedral tail
    "mythic": "aecho=0.85:0.9:120|240:0.35|0.2,lowpass=f=11000",
    # grime: post-apoc dirt — analog saturation, low-end weight, tamed clean top.
    # Applied to EVERY voice on top of any speaker fx so nothing sounds studio-clean.
    "grime": "acompressor=threshold=0.09:ratio=3:attack=5:release=120,"
             "asoftclip=type=tanh,equalizer=f=140:t=q:w=1.0:g=2,"
             "equalizer=f=4200:t=q:w=2.0:g=-2,aexciter=amount=1.5:blend=2,"
             "alimiter=limit=0.95",
}

GLOBAL_FX = None   # name of an FX_PRESETS chain layered on every segment

_lock = threading.Lock()
FALLBACKS = set()   # speaker keys whose configured voice wasn't usable


# ---------------------------------------------------------------- helpers
def log(msg):
    with _lock:
        print(msg, flush=True)


def run(cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, **kw)


def load_env_key():
    key = os.environ.get("ELEVENLABS_API_KEY")
    if key:
        return key.strip()
    for envf in (ROOT / ".env", ROOT.parent / ".env"):   # audiobook/, then repo root
        if not envf.exists():
            continue
        for line in envf.read_text().splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[7:].strip()
            if line.startswith("ELEVENLABS_API_KEY") and "=" in line:
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def http_json(url, key):
    req = urllib.request.Request(url, headers={"xi-api-key": key})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def ffprobe_seconds(path):
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "default=nw=1:nk=1", str(path)]).stdout.decode()
    return float(out.strip())


# ---------------------------------------------------------------- voices
def resolve_voices(casting, key, verbose=False):
    """Map every casting key -> a working voice_id for this account."""
    account = {}
    if key:
        try:
            data = http_json(f"{API}/voices", key)
            for v in data.get("voices", []):
                account[v["name"].lower()] = v["voice_id"]
            account_ids = {v["voice_id"] for v in data.get("voices", [])}
        except Exception as e:  # noqa: BLE001
            log(f"  ! could not list account voices ({e}); using configured IDs")
            account_ids = set()
    else:
        account_ids = set()

    default_id = casting["default"]["voice_id"]
    resolved, report = {}, []
    for spk, cfg in casting.items():
        if spk in ("_comment", "model", "output_format") or not isinstance(cfg, dict):
            continue
        if "voice_id" not in cfg:
            continue
        vid, vname = cfg["voice_id"], cfg.get("voice_name", "")
        how = "configured-id"
        if account_ids:
            if vid in account_ids:
                how = "account-id"
            elif vname.lower() in account:
                vid, how = account[vname.lower()], f"by-name:{vname}"
            else:
                how = "id-not-in-account (will still try)"
        resolved[spk] = vid
        report.append((spk, vname or vid, how))
    if verbose:
        log("\n  Voice resolution:")
        for spk, name, how in sorted(report):
            log(f"    {spk:<14} {name:<12} [{how}]")
    return resolved, default_id


# ---------------------------------------------------------------- synth
def cache_key(text, voice_id, model, settings):
    blob = json.dumps([text, voice_id, model, settings], sort_keys=True)
    return hashlib.sha1(blob.encode()).hexdigest()


class _VoiceUnavailable(Exception):
    """The voice_id can't be used on this account (not added / no access)."""


def _synth_one(voice_id, body, formats, key, out_path):
    for fi, fmt in enumerate(formats):
        url = f"{API}/text-to-speech/{voice_id}?output_format={fmt}"
        for attempt in range(4):
            data = json.dumps(body).encode()
            req = urllib.request.Request(
                url, data=data, method="POST",
                headers={"xi-api-key": key, "accept": "audio/mpeg",
                         "content-type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=180) as r:
                    out_path.write_bytes(r.read())
                return
            except urllib.error.HTTPError as e:
                msg = e.read().decode(errors="ignore")[:300]
                low = msg.lower()
                if e.code == 422 and "speed" in body["voice_settings"]:
                    body["voice_settings"].pop("speed", None)      # retry w/o speed
                    continue
                if e.code == 422 and "style" in body["voice_settings"]:
                    body["voice_settings"].pop("style", None)      # then w/o style
                    continue
                if (e.code in (400, 401, 403, 422)
                        and any(k in low for k in ("output_format", "tier",
                                "subscription", "plan", "can not use", "cannot use"))
                        and fi < len(formats) - 1):
                    break                                          # try next format
                if (e.code == 404 or (e.code in (400, 422) and "voice" in low
                        and any(k in low for k in ("not found", "not_found",
                                "does not exist", "access", "invalid")))):
                    raise _VoiceUnavailable(f"{e.code}: {msg}") from None
                if e.code in (429, 500, 502, 503) and attempt < 3:
                    import time
                    time.sleep(2 * (attempt + 1))
                    continue
                raise RuntimeError(f"TTS {e.code}: {msg}") from None
    raise RuntimeError("TTS failed after retries / all formats rejected")


def synth(text, voice_id, model, settings, out_path, key,
          prev_text="", next_text="", fallback_voice=None, label=""):
    if not key:
        raise RuntimeError(
            "cache miss but no ELEVENLABS_API_KEY — cannot synthesize. "
            "(With --skip-synth the cache must already be complete.)")
    body = {
        "text": text,
        "model_id": model,
        "voice_settings": dict(settings),
        "previous_text": prev_text[-400:] if prev_text else None,
        "next_text": next_text[:400] if next_text else None,
    }
    body = {k: v for k, v in body.items() if v is not None}

    # highest-quality format first; downgrade only if the plan can't use it
    formats, seen = [], set()
    for f in (OUTPUT_FMT, "mp3_44100_192", "mp3_44100_128"):
        if f not in seen:
            formats.append(f); seen.add(f)

    voices = [voice_id]
    if fallback_voice and fallback_voice != voice_id:
        voices.append(fallback_voice)
    for vi, vid in enumerate(voices):
        try:
            _synth_one(vid, body, formats, key, out_path)
            if vi > 0:
                FALLBACKS.add(label or voice_id)
                log(f"  ! {label or voice_id}: voice {voice_id} not usable on "
                    f"this account — used default voice instead")
            return
        except _VoiceUnavailable:
            if vi + 1 < len(voices):
                continue
            raise RuntimeError(
                f"voice {voice_id} unavailable and no working fallback "
                f"({label})") from None


# ---------------------------------------------------------------- segments
def speaker_cfg(casting, spk):
    return casting.get(spk, casting["default"])


def gen_silence(seconds, path):
    if path.exists():
        return
    run(["ffmpeg", "-y", "-f", "lavfi", "-i",
         f"anullsrc=r=44100:cl=mono", "-t", f"{seconds:.3f}",
         "-c:a", "libmp3lame", "-b:a", MP3_BR, str(path)])


def apply_fx(src, dst, fx):
    if not fx or fx not in FX_PRESETS:
        if src != dst:
            run(["ffmpeg", "-y", "-i", str(src), "-c", "copy", str(dst)])
        return
    run(["ffmpeg", "-y", "-i", str(src), "-af", FX_PRESETS[fx],
         "-c:a", "libmp3lame", "-b:a", MP3_BR, str(dst)])


def build_chapter(chap, casting, resolved, default_id, model, key,
                  say_title, dry, concurrency):
    """Returns (chapter_m4a_path, char_count, speaker_counts)."""
    cid = chap["id"]
    spath = SCRIPTS / f"{cid}.json"
    if not spath.exists():
        raise FileNotFoundError(f"missing script: {spath} (run script generation first)")
    script = json.loads(spath.read_text())
    segments = list(script["segments"])

    # optional spoken chapter title
    if say_title and chap.get("say"):
        segments.insert(0, {"speaker": "narrator", "text": chap["say"] + "."})
        segments.insert(1, {"speaker": "pause", "seconds": 0.9})

    char_count, spk_counts = 0, {}
    jobs = []  # (idx, text, voice_id, settings, raw_path, prev, nxt, fx)
    spoken_texts = [(s.get("text") or "").strip() for s in segments
                    if s.get("speaker") != "pause" and (s.get("text") or "").strip()]
    sp = 0  # pointer into spoken_texts
    for i, seg in enumerate(segments):
        spk = seg.get("speaker", "narrator")
        if spk == "pause":
            continue
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        cfg = speaker_cfg(casting, spk)
        vid = resolved.get(spk, default_id)
        settings = dict(cfg["settings"])
        char_count += len(text)
        spk_counts[spk] = spk_counts.get(spk, 0) + 1
        # neighbour context for prosody continuity across segment boundaries
        prev_t = spoken_texts[sp - 1] if sp > 0 else ""
        nxt_t = spoken_texts[sp + 1] if sp + 1 < len(spoken_texts) else ""
        sp += 1
        ck = cache_key(text, vid, model, settings)
        raw = CACHE / f"{ck}.mp3"
        jobs.append((i, text, vid, settings, raw, prev_t, nxt_t, cfg.get("fx"), spk))

    if dry:
        return None, char_count, spk_counts

    # synthesize (cache-aware, parallel)
    def work(j):
        i, text, vid, settings, raw, prev_t, nxt_t, _fx, spk = j
        if not raw.exists():
            synth(text, vid, model, settings, raw, key, prev_t, nxt_t,
                  fallback_voice=default_id, label=spk)
        return i

    todo = [j for j in jobs if not j[4].exists()]
    if todo:
        log(f"  [{cid}] synthesizing {len(todo)}/{len(jobs)} segments "
            f"({len(jobs) - len(todo)} cached)")
        with futures.ThreadPoolExecutor(max_workers=concurrency) as ex:
            for n, _ in enumerate(ex.map(work, todo), 1):
                if n % 25 == 0:
                    log(f"  [{cid}]   {n}/{len(todo)}")
    else:
        log(f"  [{cid}] all {len(jobs)} segments cached")

    # post-FX + build concat list with pacing gaps
    listfile = BUILD / f"_{cid}.txt"
    lines, prev_spk = [], None
    job_by_idx = {j[0]: j for j in jobs}
    for i, seg in enumerate(segments):
        spk = seg.get("speaker", "narrator")
        if spk == "pause":
            sec = float(seg.get("seconds", 1.0))
            sf = CACHE / f"sil_{int(sec*1000)}.mp3"
            gen_silence(sec, sf)
            lines.append(f"file '{sf}'")
            prev_spk = None
            continue
        if i not in job_by_idx:
            continue
        _, text, vid, settings, raw, _, _, fx, _spk = job_by_idx[i]
        seg_path = SEG / f"{raw.stem}{'_'+fx if fx else ''}.mp3"
        if not seg_path.exists():
            apply_fx(raw, seg_path, fx)
        # pacing: base beat, longer when the speaker changes
        gap = 0.28 if spk == prev_spk else 0.5
        gs = CACHE / f"sil_{int(gap*1000)}.mp3"
        gen_silence(gap, gs)
        lines.append(f"file '{seg_path}'")
        lines.append(f"file '{gs}'")
        prev_spk = spk
    listfile.write_text("\n".join(lines) + "\n")

    chap_out = CH / f"{cid}.m4a"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(listfile),
         "-c:a", "aac", "-b:a", AAC_BR, "-ar", "44100", str(chap_out)])
    return chap_out, char_count, spk_counts


# ---------------------------------------------------------------- cover
def make_cover(book, path):
    if path.exists():
        return path
    fonts = [
        "/System/Library/Fonts/Supplemental/Futura.ttc",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/Library/Fonts/Arial.ttf",
    ]
    font = next((f for f in fonts if Path(f).exists()), None)
    title = book["title"].replace(":", r"\:").replace("'", "")
    author = book["author"].replace(":", r"\:").replace("'", "")
    base = "color=c=0x0b1f1a:s=1500x1500"
    try:
        if font:
            vf = (f"drawtext=fontfile='{font}':text='{title}':fontcolor=0x6ef7c4:"
                  f"fontsize=150:x=(w-text_w)/2:y=560,"
                  f"drawtext=fontfile='{font}':text='{author}':fontcolor=white:"
                  f"fontsize=58:x=(w-text_w)/2:y=820")
            run(["ffmpeg", "-y", "-f", "lavfi", "-i", base, "-vf", vf,
                 "-frames:v", "1", str(path)])
        else:
            run(["ffmpeg", "-y", "-f", "lavfi", "-i", base,
                 "-frames:v", "1", str(path)])
    except subprocess.CalledProcessError:
        run(["ffmpeg", "-y", "-f", "lavfi", "-i", base, "-frames:v", "1", str(path)])
    return path


# ---------------------------------------------------------------- assemble
def assemble(book, chapter_files, durations, out_path, cover):
    concat = BUILD / "_book.txt"
    concat.write_text("\n".join(f"file '{p}'" for p in chapter_files) + "\n")
    book_audio = BUILD / "_book.m4a"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat),
         "-c", "copy", str(book_audio)])

    meta = [";FFMETADATA1",
            f"title={book['title']}",
            f"artist={book['author']}",
            f"album={book['title']}",
            f"genre={book.get('genre','Fiction')}",
            f"date={book.get('year','')}",
            f"description={book.get('description','')}",
            f"composer={book.get('narrator','')}"]
    t = 0
    for ch, dur in zip(book["chapters"], durations):
        start = int(t * 1000)
        end = int((t + dur) * 1000)
        meta += ["[CHAPTER]", "TIMEBASE=1/1000",
                 f"START={start}", f"END={end}", f"title={ch['title']}"]
        t += dur
    metaf = BUILD / "_meta.txt"
    metaf.write_text("\n".join(meta) + "\n")

    run(["ffmpeg", "-y", "-i", str(book_audio), "-i", str(metaf),
         "-i", str(cover), "-map", "0:a", "-map", "2:v",
         "-map_metadata", "1", "-c", "copy", "-c:v", "mjpeg",
         "-disposition:v:0", "attached_pic",
         "-movflags", "+faststart", "-f", "mp4", str(out_path)])


# ---------------------------------------------------------------- casting reel
GENERIC_LINE = {
    "narrator": "The jungle exhaled around her, wet and electric, and somewhere "
                "beneath the roots the broken god was still breathing.",
    "epigraph": "They broke the god in two, and neither side has won.",
}


def pick_lines(book, casting):
    """One representative real line per speaker, drawn from the scripts."""
    want = [k for k in casting
            if k not in ("_comment", "model", "output_format", "default")
            and isinstance(casting[k], dict)]
    best = {}
    for ch in book["chapters"]:
        sp = SCRIPTS / f"{ch['id']}.json"
        if not sp.exists():
            continue
        for seg in json.loads(sp.read_text())["segments"]:
            s = seg.get("speaker")
            if s not in want:
                continue
            t = (seg.get("text") or "").strip()
            if not (40 <= len(t) <= 260):
                continue
            # prefer the first solid mid-length line we see for each speaker
            if s not in best:
                best[s] = t
    for s in want:
        best.setdefault(s, GENERIC_LINE.get(
            s, GENERIC_LINE["narrator"] if s == "narrator" else
            "Wran is awake. We move at first light, and we do not stop."))
    return best


def build_casting_reel(book, casting, resolved, default_id, model, key,
                        concurrency):
    reel_dir = BUILD / "casting_reel"
    reel_dir.mkdir(parents=True, exist_ok=True)
    lines = pick_lines(book, casting)
    nar = casting.get("narrator", casting["default"])
    nar_vid = resolved.get("narrator", default_id)

    order = ["narrator", "epigraph", "kaiya", "shim", "eros", "arryn", "ayala",
             "petr", "brig", "wellington", "heron", "dredge", "feathers",
             "soraiya", "wran", "mishu", "elanon", "hasinth", "lin", "nash",
             "piper", "kit", "emperor", "sikka", "zealot", "tribal", "hybrid",
             "captain", "avalon", "edge", "old_wrannaman", "crowd",
             "misc_male", "misc_female", "system", "announcer"]
    order = [s for s in order if s in lines] + \
            [s for s in lines if s not in order]

    total_chars = sum(len(lines[s]) for s in order) + \
        sum(len(s) for s in order)  # + the spoken labels
    log(f"Casting reel: {len(order)} voices, ~{total_chars:,} characters "
        f"(this is the cheap part).")

    def make(spk):
        cfg = speaker_cfg(casting, spk)
        vid = resolved.get(spk, default_id)
        settings = dict(cfg["settings"])
        line = lines[spk]
        raw = CACHE / f"{cache_key(line, vid, model, settings)}.mp3"
        if not raw.exists():
            synth(line, vid, model, settings, raw, key,
                  fallback_voice=default_id, label=spk)
        seg = SEG / f"{raw.stem}{'_'+cfg['fx'] if cfg.get('fx') else ''}.mp3"
        if not seg.exists():
            apply_fx(raw, seg, cfg.get("fx"))
        # spoken label in the narrator voice: "Kaiya."
        label = f"{spk.replace('_', ' ').title()}."
        lraw = CACHE / f"{cache_key(label, nar_vid, model, dict(nar['settings']))}.mp3"
        if not lraw.exists():
            synth(label, nar_vid, model, dict(nar["settings"]), lraw, key,
                  fallback_voice=default_id, label=f"label:{spk}")
        return spk, seg, lraw

    with futures.ThreadPoolExecutor(max_workers=concurrency) as ex:
        done = {s: (seg, lab) for s, seg, lab in ex.map(make, order)}

    gap = CACHE / "sil_500.mp3"
    gen_silence(0.5, gap)
    beat = CACHE / "sil_900.mp3"
    gen_silence(0.9, beat)
    listing = []
    for spk in order:
        seg, lab = done[spk]
        out = reel_dir / f"{order.index(spk):02d}_{spk}.mp3"
        run(["ffmpeg", "-y", "-i", str(seg), "-c", "copy", str(out)])
        listing += [f"file '{lab}'", f"file '{gap}'",
                    f"file '{seg}'", f"file '{beat}'"]
        log(f"  {spk:<14} -> {out.name}")
    lf = BUILD / "_reel.txt"
    lf.write_text("\n".join(listing) + "\n")
    reel = BUILD / "casting_reel.m4a"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lf),
         "-c:a", "aac", "-b:a", AAC_BR, "-ar", "44100", str(reel)])
    log(f"\nFull casting reel -> {reel}")
    log(f"Per-voice clips    -> {reel_dir}/")
    fb = sorted(s for s in FALLBACKS if not s.startswith("label:"))
    if fb:
        log(f"\n  {len(fb)} voice(s) NOT usable on your account — these clips used "
            f"the default (Brian) voice and MUST be recast:")
        log("    " + ", ".join(fb))
        log("  Fix: open elevenlabs.io Voice Library, add a voice you like to "
            "'My Voices', put its name/ID in casting.json for that speaker.")
    else:
        log("\n  All cast voices synthesized on their configured voice (no fallbacks).")
    log("\nListen, then tell me which voices to recast (one line each in casting.json).")


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Build the Wrannaman multi-voice audiobook.")
    ap.add_argument("--dry-run", action="store_true",
                    help="No API calls. Report segments, cast usage, cost estimate.")
    ap.add_argument("--check-voices", action="store_true",
                    help="List how each cast voice resolves on your account, then exit.")
    ap.add_argument("--sample", action="store_true",
                    help="Synthesize one real line per cast voice into a casting "
                         "reel (cheap) so you can audition the cast, then exit.")
    ap.add_argument("--chapters", default="",
                    help="Comma list of chapter ids to build (default: all).")
    ap.add_argument("--skip-synth", action="store_true",
                    help="Assemble only (requires cache already populated).")
    ap.add_argument("--no-titles", action="store_true",
                    help="Do not speak chapter titles.")
    ap.add_argument("--model", default="",
                    help="Override TTS model (default from casting.json).")
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--rate", type=float, default=0.00018,
                    help="USD per character for the cost estimate (your plan varies).")
    ap.add_argument("--output", default=str(BUILD / "Wrannaman.m4b"))
    ap.add_argument("--cover", default=str(ROOT / "cover.jpg"))
    args = ap.parse_args()

    for d in (BUILD, CACHE, SEG, CH):
        d.mkdir(parents=True, exist_ok=True)

    book = json.loads((ROOT / "book.json").read_text())
    casting = json.loads((ROOT / "casting.json").read_text())
    global OUTPUT_FMT
    OUTPUT_FMT = casting.get("output_format", "mp3_44100_128")
    model = args.model or casting.get("model", "eleven_multilingual_v2")
    key = load_env_key()

    chapters = book["chapters"]
    if args.chapters:
        want = {c.strip() for c in args.chapters.split(",")}
        chapters = [c for c in chapters if c["id"] in want]
    book = {**book, "chapters": chapters}

    if args.check_voices:
        if not key:
            log("No ELEVENLABS_API_KEY found — showing configured IDs only.")
        resolve_voices(casting, key, verbose=True)
        return

    resolved, default_id = resolve_voices(casting, key, verbose=args.dry_run)

    if not args.dry_run and not args.skip_synth and not key:
        log("\nERROR: ELEVENLABS_API_KEY is not set.")
        log("  export ELEVENLABS_API_KEY=sk_...   (or add it to audiobook/.env)")
        log("  Then re-run.  Use --dry-run first for a free cost estimate.")
        sys.exit(1)

    if args.sample:
        build_casting_reel(book, casting, resolved, default_id, model, key,
                           args.concurrency)
        return

    total_chars, all_spk, durations, ch_files = 0, {}, [], []
    for chap in chapters:
        cfile, chars, spk_counts = build_chapter(
            chap, casting, resolved, default_id, model, key,
            say_title=book.get("speak_chapter_titles", True) and not args.no_titles,
            dry=args.dry_run, concurrency=args.concurrency)
        total_chars += chars
        for s, n in spk_counts.items():
            all_spk[s] = all_spk.get(s, 0) + n
        if cfile:
            dur = ffprobe_seconds(cfile)
            durations.append(dur)
            ch_files.append(cfile)
            log(f"  [{chap['id']}] chapter ready  ({dur/60:.1f} min)")

    log("\n" + "=" * 60)
    log(f"Chapters: {len(chapters)}   Characters (billed): {total_chars:,}")
    log(f"Est. cost @ ${args.rate}/char: ${total_chars * args.rate:,.2f}  "
        f"(estimate only — depends on your ElevenLabs plan/credits)")
    log("Cast line counts:")
    for s, n in sorted(all_spk.items(), key=lambda x: -x[1]):
        log(f"  {s:<14} {n}")

    if args.dry_run:
        log("\nDry run complete. No audio generated, nothing billed.")
        log("Next:  export ELEVENLABS_API_KEY=...  &&  python3 build_audiobook.py")
        return

    fb = sorted(s for s in FALLBACKS if not s.startswith("label:"))
    if fb:
        log(f"\n  WARNING: {len(fb)} voice(s) fell back to the default voice "
            f"(not usable on your account): {', '.join(fb)}")
        log("  Recast these in casting.json for full quality.")

    log("\nAssembling .m4b ...")
    cover = make_cover(book, Path(args.cover))
    out = Path(args.output)
    assemble(book, ch_files, durations, out, cover)
    total_min = sum(durations) / 60
    log(f"\nDone -> {out}")
    log(f"Runtime: {total_min:.0f} min ({total_min/60:.1f} h) across {len(ch_files)} chapters.")


if __name__ == "__main__":
    OUTPUT_FMT = "mp3_44100_128"
    main()
