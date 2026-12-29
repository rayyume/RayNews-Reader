"""Persistent speech segments and decoded MP3 assembly for podcast episodes."""

from __future__ import annotations

from array import array
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import logging
import math
from pathlib import Path
import re
import random
import subprocess
import sys
import tempfile
import time
import wave

from podcast_preparation import (broadcast_phrases, contiguous, kokoro_zh_input, prepare_spoken,
                                 speech_chunks, speech_phrases)
from podcast_script import speech_units
from podcast_tuning import SpeechReview, analyze, confirms_repair, number_cues, variants
from tts_service import synthesize, worker_count


RATE = 24000
AUDIO_MIME = "audio/mpeg"
MUSIC_FORMATS = {".mp3": "mp3", ".wav": "wav"}
MUSIC_LEAD = 2.4
MUSIC_TAIL = 2.8
NEWS_STORY_GAP = .95
NEWS_SECTION_GAP = 1.15
PODCAST_LOUDNESS_LUFS = -16.0
PODCAST_MAX_TRUE_PEAK_DBTP = -1.0
_MASTER_LOUDNESS_RANGE = 11
_SECTION_GAP = .72
_INTRO_PHRASE_GAP = .55
_PHRASE_GAPS = {"sentence": .51, "clause": .22, "semicolon": .30, "forced": .12}
_STORY_PHRASE_LIMIT = 60
_QUIET_FRAME_SECONDS = .02
_QUIET_PEAK = 128
_CUE_LEAD = .9
_MUSIC_ATTACK = .22
_MUSIC_RELEASE = .32


class AudioError(RuntimeError):
    pass


class SegmentError(AudioError):
    def __init__(self, message, keys):
        super().__init__(message)
        self.keys = set(keys)


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _ffmpeg(*args, timeout=120):
    try:
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-y", *map(str, args)],
                       check=True, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        raise AudioError("FFmpeg 无法解码或合成节目音频") from None


def storage_probe_audio():
    with tempfile.TemporaryDirectory(prefix="raynews-r2-probe-") as folder:
        target = Path(folder) / "probe.mp3"
        _ffmpeg("-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", "0.5",
                "-c:a", "libmp3lame", "-b:a", "64k", target, timeout=10)
        return target.read_bytes()


def inspect_audio(path, *, decode=False):
    try:
        probe = subprocess.run([
            "ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_name",
            "-of", "json", str(path),
        ], check=True, capture_output=True, timeout=20)
        parsed = json.loads(probe.stdout)
        length = path.stat().st_size
        seconds = float(parsed["format"]["duration"])
        if not 0 < seconds < 7200 or length < 256 or [s["codec_name"] for s in parsed["streams"]] != ["mp3"]:
            raise ValueError("invalid MP3 metadata")
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
        raise AudioError("节目 MP3 无法读取或音频为空") from None
    if decode:
        _ffmpeg("-i", path, "-map", "0:a:0", "-f", "null", "-")
    return {"duration": seconds, "size": length, "mime": AUDIO_MIME}


def _loudness_stats(source, peak):
    filters = f"loudnorm=I={PODCAST_LOUDNESS_LUFS}:TP={peak}:LRA={_MASTER_LOUDNESS_RANGE}"
    try:
        probe = subprocess.run([
            "ffmpeg", "-nostdin", "-hide_banner", "-v", "info", "-xerror",
            "-i", str(source), "-map", "0:a:0", "-af", filters + ":print_format=json", "-f", "null", "-",
        ], check=True, capture_output=True, timeout=120)
        match = re.search(rb'\{\s*"input_i"[^}]+\}', probe.stderr)
        if match:
            raw = json.loads(match[0])
            result = {field: float(raw[field]) for field in
                      ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")}
            if all(math.isfinite(value) for value in result.values()):
                return filters, result
    except (OSError, subprocess.SubprocessError, KeyError, ValueError):
        pass
    raise AudioError("无法测量节目响度，音频可能为空")


def master_mp3(source, target):
    """Master a mixed episode or excerpt, then measure the encoded output."""
    for peak in (-1.5, -2.0):
        filters, measure = _loudness_stats(source, peak)
        filters += (
            f":measured_I={measure['input_i']}:measured_TP={measure['input_tp']}"
            f":measured_LRA={measure['input_lra']}:measured_thresh={measure['input_thresh']}"
            f":offset={measure['target_offset']}:linear=true"
        )
        _ffmpeg("-i", source, "-map", "0:a:0", "-af", filters,
                "-ar", RATE, "-ac", 1, "-c:a", "libmp3lame", "-b:a", "64k", target)
        _, mastered = _loudness_stats(target, peak)
        if (abs(mastered["input_i"] - PODCAST_LOUDNESS_LUFS) <= 1
                and mastered["input_tp"] <= PODCAST_MAX_TRUE_PEAK_DBTP):
            return {"integrated_lufs": mastered["input_i"], "true_peak_dbtp": mastered["input_tp"]}
    raise AudioError("节目响度或真峰值超出母带验收范围")


def _duration(path):
    with wave.open(str(path), "rb") as audio:
        if audio.getframerate() != RATE or audio.getnchannels() != 1 or audio.getsampwidth() != 2:
            raise AudioError("段落音频格式异常")
        expected = audio.getnframes()
        if expected < RATE // 10 or len(audio.readframes(expected)) != 2 * expected:
            raise AudioError("段落音频缺失或不完整")
        return expected / RATE


def _asset(folder, settings, kind):
    configured = settings["assets"].get(kind)
    if not configured:
        return None
    path = folder / "assets" / configured
    if not path.is_file():
        raise AudioError("找不到配置的节目音乐文件")
    return path


def _music_file(path):
    return path.suffix.lower() in MUSIC_FORMATS and path.is_file() and not path.is_symlink()


def choose_background(root):
    folder = root / "assets" / "background"
    if not folder.is_dir():
        return ""
    tracks = sorted(path.name for path in folder.iterdir() if not path.name.startswith(".") and _music_file(path))
    return random.choice(tracks) if tracks else ""


def _background(root, name):
    if not name:
        return None
    if Path(name).name != name or name in {".", ".."}:
        raise AudioError("背景音乐文件名无效")
    path = root / "assets" / "background" / name
    if not _music_file(path):
        raise AudioError("找不到此期已选的背景音乐文件")
    return path


def _music_input(path, *, loop=True):
    source = ("-protocol_whitelist", "file", "-f", MUSIC_FORMATS[path.suffix.lower()], "-i", path)
    return ("-stream_loop", "-1", *source) if loop else source


def _mean_db(inputs, *, seconds=None, speech_only=False):
    limit = ("-t", str(seconds)) if seconds is not None else ()
    filters = "aformat=channel_layouts=mono,"
    if speech_only:
        filters += "silenceremove=stop_periods=-1:stop_duration=0.16:stop_threshold=-46dB:stop_silence=0.07,"
    try:
        probe = subprocess.run([
            "ffmpeg", "-nostdin", "-hide_banner", "-v", "info", "-xerror",
            *map(str, inputs), *limit, "-af", filters + "volumedetect", "-f", "null", "-",
        ], check=True, capture_output=True, timeout=120)
        mean = re.search(rb"mean_volume:\s+(-?[0-9.]+) dB", probe.stderr)
        if mean:
            return float(mean[1])
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    raise AudioError("无法测量音频响度")


def _background_mix(inputs, track, elapsed, volume, speech_ranges, transitions):
    voice = _mean_db(inputs, speech_only=True)
    music = _mean_db(_music_input(track, loop=False), seconds=45)
    if music < -80:
        raise AudioError("背景音乐素材近乎静音")
    gain = max(-40, min(35, voice - music))
    total = elapsed + MUSIC_LEAD + MUSIC_TAIL
    speech_volume = volume / 100
    # A paragraph is one narration region. Its internal breaths leave the
    # music down, while a real gap has enough time to reach the full bed level.
    ducks = [
        f"clip(min((t-{start - _MUSIC_ATTACK:.3f})/{_MUSIC_ATTACK},"
        f"({end + _MUSIC_RELEASE:.3f}-t)/{_MUSIC_RELEASE}),0,1)"
        for start, end in speech_ranges
    ]
    # Keep the music bed below speech between news stories. Restore the
    # original level at the opening and closing, with a gentler chapter cue.
    story_gap = max(speech_volume, 10 ** (-8 / 20))
    section_gap = max(story_gap, 10 ** (-4 / 20))
    body_start = max(0, speech_ranges[0][0] - _MUSIC_ATTACK) if speech_ranges else MUSIC_LEAD
    body_end = speech_ranges[-1][1] + _MUSIC_RELEASE if speech_ranges else total - MUSIC_TAIL
    body = f"clip(min((t-{body_start:.3f})/.25,({body_end:.3f}-t)/.25),0,1)"
    cues = [f"clip(min((t-{start:.3f})/.2,({end:.3f}-t)/.2),0,1)" for start, end in transitions]
    ceiling = f"1-({1-story_gap:.4f}-{section_gap-story_gap:.4f}*min(1,{' + '.join(cues) or '0'}))*{body}"
    envelope = f"{speech_volume:.3f}+(({ceiling})-{speech_volume:.3f})*(1-min(1,{' + '.join(ducks) or '0'}))"
    filters = (
        f"[0:a]adelay={round(MUSIC_LEAD * 1000)},apad=pad_dur={MUSIC_TAIL}[voice];"
        f"[1:a]aresample={RATE},aformat=channel_layouts=mono,"
        f"volume={gain:.2f}dB,volume='{envelope}':eval=frame,"
        f"afade=t=in:d=0.65,afade=t=out:st={total - 1.8:.3f}:d=1.8[bed];"
        "[voice][bed]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95:latency=1"
    )
    return (*_music_input(track), "-filter_complex", filters), {
        "music_source_dbfs": music, "speech_dbfs": voice, "music_gain_db": round(gain, 2),
        "music_gap_dbfs": round(music + gain + 20 * math.log10(story_gap), 2),
        "music_section_gap_dbfs": round(music + gain + 20 * math.log10(section_gap), 2),
        "music_under_speech_dbfs": round(music + gain + 20 * math.log10(speech_volume), 2),
        "intro_seconds": MUSIC_LEAD, "outro_seconds": MUSIC_TAIL,
    }


def _edge_silence(path, *, at_start, limit):
    """Measure the quiet edge of a normalized speech clip in 20 ms frames."""
    with wave.open(str(path), "rb") as audio:
        rate = audio.getframerate()
        count = min(audio.getnframes(), round(rate * limit))
        if not at_start:
            audio.setpos(audio.getnframes() - count)
        samples = array("h", audio.readframes(count))
    if sys.byteorder == "big":
        samples.byteswap()
    if not at_start:
        samples.reverse()
    frame = round(rate * _QUIET_FRAME_SECONDS)
    for i in range(0, len(samples), frame):
        if any(abs(sample) > _QUIET_PEAK for sample in samples[i:i + frame]):
            return i / rate
    return len(samples) / rate


def _phrases(segment):
    key, spoken = segment["key"], segment["spoken"]
    if key == "intro":
        groups = re.split(r"(?<=。)(?=接下来)", spoken, maxsplit=1)
    else:
        groups = [spoken]
    if key.startswith("article-"):
        split = broadcast_phrases if segment.get("unit_retry") else speech_phrases
        return split(spoken, _STORY_PHRASE_LIMIT, segment.get("phrasing", ()))
    return [part for group in groups for part in speech_phrases(group)]


def _speech_parts(segment):
    return [part.text for part in _phrases(segment)]


def _phrase_gaps(segment):
    return [(_INTRO_PHRASE_GAP if segment["key"] == "intro" else _PHRASE_GAPS[part.boundary])
            for part in _phrases(segment)[:-1]]


def _pause_after(key, next_key):
    if not next_key:
        return 0
    if key == "brand":
        return .85
    if key == "intro":
        return .90
    if next_key == "outro":
        return 1.05
    if key.startswith("article-"):
        return NEWS_SECTION_GAP if next_key.startswith("section-") else NEWS_STORY_GAP
    return _SECTION_GAP if key.startswith("section-") else .35


def estimate_speech_seconds(segment, rate):
    return speech_units(segment["spoken"]) / rate + sum(_phrase_gaps(segment))


def estimate_episode_seconds(segments, rate, background):
    """Use calibrated speech rate only for spoken words, never for fixed pauses or music."""
    seconds = MUSIC_LEAD + MUSIC_TAIL if background else 0
    for index, segment in enumerate(segments):
        key = segment["key"]
        next_key = segments[index + 1]["key"] if index + 1 < len(segments) else ""
        seconds += estimate_speech_seconds(segment, rate) + _pause_after(key, next_key)
    return round(seconds)


def _quiet_intervals(path, speed):
    """Measure only sustained, low-peak interior quiet. Ignore attack and release."""
    frame = RATE // 100
    with wave.open(str(path), "rb") as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (RATE, 1, 2):
            return []
        if wav.getnframes() > RATE * 60:
            return []
        samples = array("h", wav.readframes(wav.getnframes()))
    if sys.byteorder == "big":
        samples.byteswap()
    peak = max(map(abs, samples), default=0)
    threshold = min(_QUIET_PEAK, peak // 50)
    minimum = int(max(.10, min(.16, .12 / speed)) * RATE)
    gaps, start = [], None
    for pos in range(0, len(samples), frame):
        if max(map(abs, samples[pos:pos + frame])) <= threshold:
            if start is None:
                start = pos
        elif start is not None:
            if start >= RATE // 10 and pos - start >= minimum and len(samples) - pos >= RATE // 10:
                gaps.append((start, pos))
            start = None
    return gaps


def _unmarked_gaps(text, path, gaps):
    """Reserve punctuation breaths. Only edit measured silence, never predicted sample positions."""
    clauses = [speech_units(part) for part in re.split(r"[，。！？；：、,.!?;:]+", text)]
    clauses = [weight for weight in clauses if weight]
    if not clauses or len(gaps) < len(clauses):
        return []
    if len(clauses) == 1:
        return gaps

    # Compare positions on a timeline excluding leading/trailing and interior
    # silence. Preserve both the longest breaths and ambiguous nearby gaps.
    lead = _edge_silence(path, at_start=True, limit=2)
    tail = _edge_silence(path, at_start=False, limit=2)
    active = (_duration(path) - lead - tail) * RATE - sum(b - a for a, b in gaps)
    if active <= 0:
        return []
    total = sum(clauses)
    marks = [sum(clauses[:i]) for i in range(1, len(clauses))]
    reserved = set(sorted(gaps, key=lambda gap: gap[1] - gap[0], reverse=True)[:len(marks)])
    elapsed = lead * RATE
    result = []
    for a, b in gaps:
        position = (a - elapsed) * total / active
        elapsed += b - a
        if (a, b) not in reserved and all(abs(position - mark) > max(2, total * .09) for mark in marks):
            result.append((a, b))
    return result


def _quiet_margin(speed, verified):
    buffer = max(.04, min(.07, .06 / speed))
    # Unaligned gaps may be natural breaths. Give them more room than
    # a gap confirmed between two timestamped tokens.
    return round(RATE * buffer * (.5 if verified else 1))


def _tighten_unit(path, scratch, gaps, speed, *, verified=False):
    """Preserve both phoneme edges and the cached WAV."""
    keep = _quiet_margin(speed, verified)
    with wave.open(str(path), "rb") as src:
        pcm = bytearray(src.readframes(src.getnframes()))
        params = src.getparams()
    for left, right in reversed(gaps):
        # Both endpoints lie well inside quiet frames. Crossfade 4 ms of
        # near-silence without interpreting the native host's sample order.
        a, b = left + keep, right - keep
        overlap = RATE * 4 // 1000
        for offset in range(overlap):
            i, j = 2 * (a + offset), 2 * (b + offset)
            x = int.from_bytes(pcm[i:i+2], "little", signed=True)
            y = int.from_bytes(pcm[j:j+2], "little", signed=True)
            mixed = x + (y - x) * offset // overlap
            pcm[i:i+2] = mixed.to_bytes(2, "little", signed=True)
        del pcm[2 * (a + overlap):2 * (b + overlap)]
    dest = scratch / f"timed-{fingerprint(gaps)[:12]}-{path.name}"
    with wave.open(str(dest), "wb") as out:
        out.setparams(params)
        out.writeframes(pcm)
    return dest


def _trim_edges(path, scratch):
    """Shorten only quiet outer frames. Keep 60 ms on each side and never edit cached clips."""
    if path.name.startswith("brand-"):
        return path
    lead, tail = (_edge_silence(path, at_start=start, limit=2.0) for start in (True, False))
    left, right = (max(0, round((quiet - .06) * RATE)) for quiet in (lead, tail))
    if not (left or right):
        return path
    with wave.open(str(path), "rb") as src:
        remaining = src.getnframes() - left - right
        if remaining < RATE // 10:
            return path
        dest = scratch / ("trim-" + path.name)
        if not dest.exists():
            src.setpos(left)
            with wave.open(str(dest), "wb") as out:
                out.setparams(src.getparams())
                out.writeframes(src.readframes(remaining))
        return dest


def _speech_joins(scratch, parts, targets):
    """Insert only the silence missing from a pause between spoken phrases."""
    joined, measured, padding = [], [], []
    for before, after, target in zip(parts[:-1], parts[1:], targets, strict=True):
        joined.append(before)
        quiet = (_edge_silence(before, at_start=False, limit=target)
                 + _edge_silence(after, at_start=True, limit=target))
        frames = max(0, round(RATE * (target - quiet)))
        if frames:
            silence = scratch / f"pause-{frames}.wav"
            if not silence.exists():
                with wave.open(str(silence), "wb") as output:
                    output.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
                    output.writeframes(b"\x00" * (frames * 2))
            joined.append(silence)
        padding.append(frames / RATE)
        measured.append(round(quiet + frames / RATE, 3))
    joined.append(parts[-1])
    return joined, padding, measured


def _listening_points(start, clips, trimmed, durations, padding, cues):
    """Translate pre-mix timestamps to seek points with a short spoken lead-in."""
    for i, offsets in cues.items():
        part = start + sum(durations[:i]) + sum(padding[:i])
        removed = 0
        if clips[i] != trimmed[i]:
            removed = max(0, _edge_silence(clips[i], at_start=True, limit=2) - .06)
        previous = None
        for offset in offsets:
            point = part + max(0, min(offset - removed, durations[i]) - 1.5)
            if previous is None or point - previous >= 1.5:
                yield round(point, 2)
                previous = point


class PodcastAudio:
    def __init__(self, root, settings, tts_config):
        self.root = root
        self.settings = settings
        self.tts_config = tts_config
        number_mode = settings.get("number_mode", "expand")
        self.voice_key = fingerprint([tts_config, number_mode, "phrase-timing-v2"])
        self.check_workflow = lambda: None
        self.review = None

    def enable_review(self, asr_config):
        self.review = SpeechReview(asr_config)

    def _provider_text(self, text, lang_code=None):
        """Use the same pronunciation and boundaries for synthesis and review."""
        config = self.tts_config
        if config.get("model") == "kokoro" and (lang_code or config.get("lang_code")) == "z":
            return kokoro_zh_input(text)
        return text

    def _speech(self, directory, text, lang_code=None, *, attempts=2):
        config = self.tts_config
        text = self._provider_text(text, lang_code)
        cache_parts = [self.voice_key, text]
        if lang_code and lang_code != config.get("lang_code"):
            config = {**config, "lang_code": lang_code}
            cache_parts.append(lang_code)
        if lang_code == "a" and self.tts_config.get("lang_code") == "z":
            config = {**config, "voice": "af_maple"}
            cache_parts.append("af_maple")
        key = fingerprint(cache_parts)
        path = directory / f"{key}.wav"
        if path.is_file():
            try:
                _duration(path)
                return path
            except (AudioError, EOFError, OSError, wave.Error):
                pass
        last = None
        for _ in range(attempts):
            self.check_workflow()
            try:
                with tempfile.TemporaryDirectory(dir=directory) as scratch:
                    raw = Path(scratch) / "speech.mp3"
                    output = Path(scratch) / "speech.wav"
                    try:
                        synthesize(config, text, raw)
                    except Exception:
                        if not self.tts_config.get("voice") or config.get("voice") != "af_maple" or self.tts_config["voice"] == "af_maple":
                            raise
                        self.check_workflow()
                        logging.getLogger(__name__).warning("English brand voice unavailable, using configured voice")
                        synthesize({**config, "voice": self.tts_config["voice"]}, text, raw)
                    _ffmpeg("-i", raw, "-map", "0:a:0", "-ar", RATE, "-ac", 1, "-c:a", "pcm_s16le", output)
                    _duration(output)
                    output.replace(path)
                return path
            except Exception as exc:
                last = getattr(exc, "code", str(exc) if isinstance(exc, AudioError) else type(exc).__name__)
        raise AudioError(f"语音段落合成失败（{last}）")

    def calibrate(self, directory, text):
        directory.mkdir(parents=True, exist_ok=True)
        return sum(_duration(self._speech(directory, part)) for part in speech_chunks(prepare_spoken(text)))

    def _brand_wave(self, directory, source):
        stats = source.stat()
        key = fingerprint([str(source), stats.st_size, stats.st_mtime_ns])
        path = directory / f"brand-{key}.wav"
        if path.is_file():
            try:
                _duration(path)
                return path
            except (AudioError, EOFError, OSError, wave.Error):
                pass
        with tempfile.TemporaryDirectory(dir=directory) as scratch:
            output = Path(scratch) / "brand.wav"
            _ffmpeg("-protocol_whitelist", "file", "-f", MUSIC_FORMATS[source.suffix.lower()], "-i", source,
                    "-map", "0:a:0", "-ar", RATE, "-ac", 1, "-c:a", "pcm_s16le", output)
            _duration(output)
            output.replace(path)
        return path

    def segments(self, directory, segments, on_progress):
        directory.mkdir(parents=True, exist_ok=True)
        jobs, rendered = {}, {}
        brand_asset = _asset(self.root, self.settings, "brand") if any(s["key"] == "brand" for s in segments) else None
        for segment in segments:
            if segment["key"] == "brand" and brand_asset:
                brand = self._brand_wave(directory, brand_asset)
                rendered["brand"] = [brand]
                on_progress("brand", [brand.name])
                continue
            parts = _speech_parts(segment)
            if not parts:
                raise AudioError("节目包含空白口播段落")
            language = "a" if segment["key"] == "brand" and self.tts_config.get("model") == "kokoro" else None
            jobs[segment["key"]] = [(text, language) for text in parts]
        paths, errors = {}, []
        with ThreadPoolExecutor(max_workers=worker_count(), thread_name_prefix="podcast-tts") as pool:
            # Submit unique text only once, even if multiple transitions use it.
            tasks = {part: pool.submit(self._speech, directory, *part)
                     for part in dict.fromkeys(part for parts in jobs.values() for part in parts)}
            lookup = {task: part for part, task in tasks.items()}
            remaining = {key: set(parts) for key, parts in jobs.items()}
            for task in as_completed(lookup):
                part = lookup[task]
                try:
                    paths[part] = task.result()
                except AudioError as exc:
                    errors.append(str(exc))
                    continue
                for key, wait_for in remaining.items():
                    if part in wait_for:
                        wait_for.remove(part)
                        if not wait_for:
                            on_progress(key, [paths[p].name for p in jobs[key]])
        if errors:
            # Preserve natural phrasing on the first attempt. Only split out
            # protected units if the service rejected a complete story clip.
            failed = {key for key, pending in remaining.items() if pending}
            retry = []
            for segment in segments:
                if segment["key"] not in failed or not segment["key"].startswith("article-"):
                    continue
                retry_segment = {**segment, "unit_retry": True}
                if _speech_parts(retry_segment) != _speech_parts(segment):
                    segment["unit_retry"] = True
                    retry.append(segment)
            if retry:
                self.check_workflow()
                try:
                    rendered.update(self.segments(directory, retry, on_progress))
                except SegmentError as exc:
                    raise SegmentError(errors[0], (failed - {s["key"] for s in retry}) | exc.keys) from exc
                failed.difference_update(rendered)
            if failed:
                raise SegmentError(errors[0], failed)
        return {**rendered, **{key: [paths[p] for p in parts] for key, parts in jobs.items() if key not in rendered}}

    def _measure_clip(self, path, text, hints):
        self.check_workflow()
        words = self.review.recognize(path, _duration(path))
        if not words:
            return None
        speed = float(self.tts_config.get("speed", 1.23))
        issues = []
        result = analyze(text, words, hints, _quiet_intervals(path, speed), RATE, speed,
                         path=path, issues=issues)
        if not result:
            self.review.stats["unaligned"] += 1
            return None
        return (*result, issues, words)

    def _plan_review(self, directory, requests, clip_count):
        """Scan once and allocate retries by severity, independently of show order."""
        review = self.review
        queue = []
        for key in requests:
            if key in review.decisions:
                continue
            path, text, hints = key
            result = self._measure_clip(path, text, hints)
            if not result:
                review.decisions[key] = (path, [], ())
                continue
            gaps, mismatch, score, issues, words = result
            cues = number_cues(text, words) if score < 1 else ()
            # Keep a safe default even if the time or synthesis budget runs out.
            review.decisions[key] = (path, gaps, cues)
            for _, kind in issues:
                review.stats[kind] += 1
            if score < 1:
                review.stats["mismatches"] += 1
            if mismatch is None and not issues:
                continue
            position = mismatch if mismatch is not None else issues[0][0]
            review.stats["flagged"] += 1
            # A word with a changed transcription or abnormal voiced sound
            # needs synthesis more than silence that can be safely shortened.
            priority = (bool(cues), mismatch is not None, score < 1,
                        any(kind != "linked_pause" for _, kind in issues),
                        max((b-a for a, b in gaps), default=0))
            seen = {text}
            for variant in variants(text, position, hints):
                spoken = self._provider_text(variant)
                if spoken not in seen:
                    queue.append((len(seen), priority, key, variant, issues))
                    seen.add(spoken)

        # Give each flagged clip a first chance before trying a second context.
        queue.sort(key=lambda job: (-job[0], job[1]), reverse=True)
        exhausted = set()
        for _, _, key, variant, issues in queue:
            path, text, hints = key
            selected, gaps, _ = review.decisions[key]
            if selected != path:
                continue
            if (review.remaining <= 5 or review.failures >= 2
                    or review.stats["retried"] >= clip_count // 5):
                exhausted.add(key)
                continue
            self.check_workflow()
            review.stats["retried"] += 1
            started = time.monotonic()
            try:
                alternative = self._speech(directory, variant, attempts=1)
            except AudioError:
                continue
            finally:
                review.remaining -= time.monotonic() - started
            if alternative == path or not .8 <= _duration(alternative) / _duration(path) <= 1.2:
                continue
            # The new spaces are pronunciation cues. Re-segmenting around
            # them could make a still-broken name disappear from the test.
            # Evaluate both WAVs against the same original words and offsets.
            candidate = self._measure_clip(alternative, text, hints)
            if not candidate:
                continue
            new_gaps, _, score, new_issues, words = candidate
            speed = float(self.tts_config.get("speed", 1.23))
            if (score == 1 and len(new_gaps) <= len(gaps) and not new_issues
                    and confirms_repair(text, issues, words, speed)):
                review.stats["replaced"] += 1
                review.decisions[key] = (alternative, new_gaps, ())
        review.stats["budget_skipped"] += len(exhausted)

    def _tune_clip(self, directory, scratch, text, path, hints, timing, cue_times=None):
        review = self.review
        key = (path, text, tuple(hints))
        if key not in review.decisions:
            self._plan_review(directory, [key], timing.get("clips", 0))
        selected, gaps, cues = review.decisions[key]
        if selected != path:
            timing["rephrased"] = timing.get("rephrased", 0) + 1
        if cues:
            timing["number_checks"] = timing.get("number_checks", 0) + 1
        if gaps:
            try:
                speed = float(self.tts_config.get("speed", 1.23))
                selected = _tighten_unit(selected, scratch, gaps, speed, verified=True)
                if cues:
                    margin = _quiet_margin(speed, True)
                    cues = tuple(t - sum(b-a-2*margin for a, b in gaps if b <= t*RATE) / RATE
                                 for t in cues)
                if key not in review.shortened:
                    review.shortened.add(key)
                    review.stats["shortened"] += len(gaps)
                timing["shortened"] += len(gaps)
            except (OSError, EOFError, wave.Error):
                timing["fallbacks"] += 1
        if cue_times is not None:
            cue_times.extend(cues)
        return selected

    def _review_timing(self, directory, scratch, text, path, stats, hints=(), cue_times=None):
        """Use optional recognition, otherwise keep the local Kokoro timing pass."""
        text = self._provider_text(text)
        if self.review:
            return self._tune_clip(directory, scratch, text, path, hints, stats, cue_times)
        if self.tts_config.get("model") != "kokoro" or self.tts_config.get("lang_code") != "z":
            return path
        speed = float(self.tts_config.get("speed", 1.23))
        try:
            gaps = _quiet_intervals(path, speed)
            if not gaps:
                return path
            stats["candidates"] += 1
            isolated = contiguous(text)
            if not isolated:
                gaps = _unmarked_gaps(text, path, gaps)
            minimum = .16 if isolated else max(.17, min(.28, .23 / speed))
            gaps = [(a, b) for a, b in gaps if b - a >= minimum * RATE]
            if gaps:
                corrected = _tighten_unit(path, scratch, gaps, speed)
                stats["shortened"] += len(gaps)
                return corrected
        except (AudioError, EOFError, OSError, wave.Error):
            stats["fallbacks"] += 1
        return path

    def _review_segments(self, directory, scratch, segments, paths, timing):
        pending = {}
        for segment in segments:
            key = segment["key"]
            if key == "intro" or key.startswith("article-") or (
                    self.review and (key == "outro" or key.startswith("section-"))):
                hints = tuple(segment.get("phrasing", ()))
                pending[key] = [(path, text, hints) for text, path in
                                zip(_speech_parts(segment), paths[key], strict=True)]
        if self.review:
            requests = ((path, self._provider_text(text), hints)
                        for parts in pending.values() for path, text, hints in parts)
            self._plan_review(directory, requests, timing["clips"])
        selected, check_numbers = paths.copy(), {}
        for key, parts in pending.items():
            selected[key] = []
            for i, (path, text, hints) in enumerate(parts):
                cues = []
                selected[key].append(self._review_timing(directory, scratch, text, path, timing, hints, cues))
                if cues:
                    check_numbers.setdefault(key, {})[i] = cues
        return selected, check_numbers

    def assemble(self, directory, target, segments, paths, background=""):
        chapters, durations, speech_durations, gaps, phrase_gaps = [], {}, {}, {}, {}
        timing = dict(candidates=0, shortened=0, rephrased=0, fallbacks=0, version=4,
                      split_fallbacks=sum(bool(s.get("unit_retry")) for s in segments),
                      clips=sum(len(files) for files in paths.values()))
        track = _background(self.root, background)
        mix, speech_ranges, transitions = {}, [], []
        with tempfile.TemporaryDirectory(dir=directory) as scratch:
            scratch = Path(scratch)
            paths, check_numbers = self._review_segments(directory, scratch, segments, paths, timing)
            staged, elapsed = [], 0.0
            for index, segment in enumerate(segments):
                self.check_workflow()
                key = segment["key"]
                if segment.get("chapter"):
                    chapters.append({"title": segment["chapter"],
                                     "start_seconds": round(elapsed + (MUSIC_LEAD if track else 0), 2)})
                asset = _asset(self.root, self.settings, segment.get("asset"))
                next_key = segments[index + 1]["key"] if index + 1 < len(segments) else ""
                clips = paths[key]
                trimmed = [_trim_edges(path, scratch) for path in clips]
                lengths = [_duration(path) for path in trimmed]
                speech, padding = trimmed, []
                if len(trimmed) > 1:
                    speech, padding, phrase_gaps[key] = _speech_joins(scratch, trimmed, _phrase_gaps(segment))
                seconds = sum(lengths) + sum(padding)
                if key in check_numbers:
                    # Store only seek points, never the transcript returned by ASR.
                    start = elapsed + (MUSIC_LEAD if track else 0) + (_CUE_LEAD if asset else 0)
                    for point in _listening_points(start, clips, trimmed, lengths, padding, check_numbers[key]):
                        timing.setdefault("number_review", []).append({"key": key, "start_seconds": point})
                tail = _edge_silence(speech[-1], at_start=False, limit=NEWS_SECTION_GAP)
                pause = _pause_after(key, next_key)
                if next_key:
                    goal = pause
                    head = _edge_silence(_trim_edges(paths[next_key][0], scratch), at_start=True, limit=goal)
                    pause = round(max(0, goal - tail - head), 3)
                    if next_key.startswith("section-"):
                        boundary = elapsed + MUSIC_LEAD + seconds + (_CUE_LEAD if asset else 0)
                        transitions.append((boundary - tail, boundary + pause + head))
                    gaps[key] = {"next": next_key, "target_seconds": goal,
                                 "speech_gap_seconds": round(pause + tail + head, 3)}
                if track:
                    head = _edge_silence(speech[0], at_start=True, limit=NEWS_SECTION_GAP)
                    start = elapsed + MUSIC_LEAD + (_CUE_LEAD if asset else 0)
                    if seconds > head + tail:
                        speech_ranges.append((start + head, start + seconds - tail))
                # Learn speed from speech alone; estimates add the fixed joins separately.
                speech_durations[key] = seconds - sum(phrase_gaps.get(key, ()))
                output = scratch / f"{index:03d}.wav"
                self._render_segment(scratch, speech, output, seconds, pause, asset)
                duration = _duration(output)
                durations[key] = round(duration, 2)
                elapsed += duration
                staged.append(output)
            playlist = scratch / "episode.txt"
            playlist.write_text("".join(f"file '{path.name}'\n" for path in staged))
            temp = scratch / "episode.mp3"
            inputs = ("-f", "concat", "-safe", 1, "-i", playlist)
            if track:
                backing, mix = _background_mix(
                    inputs, track, elapsed, self.settings["background_volume"], speech_ranges, transitions,
                )
                inputs += backing
            mix_file = scratch / "episode-mix.flac"
            _ffmpeg(*inputs, "-ar", RATE, "-ac", 1, "-c:a", "flac", mix_file)
            loudness = master_mp3(mix_file, temp)
            metadata = inspect_audio(temp)
            temp.replace(target)
        if self.review:
            timing["recognition"] = dict(self.review.stats)
        return {**metadata, "chapters": chapters, "segments": durations,
                "speech_seconds": speech_durations, "speech_gaps": gaps, "phrase_gaps": phrase_gaps, "mix": mix,
                "loudness": loudness, "timing": timing}

    @staticmethod
    def _render_segment(scratch, speech, output, seconds, pause, asset):
        # Segment paths are generated from hex fingerprints. The concat file
        # contains relative paths only, including deployments with spaces.
        playlist = scratch / "segment.txt"
        # Explicit absolute paths keep the staging layout independent of the working directory.
        # Use generated symlinks so user-controlled directory names never enter a concat directive.
        for path in speech:
            link = scratch / path.name
            if path != link and not link.exists():
                link.symlink_to(path.resolve())
        playlist.write_text("".join(f"file '{path.name}'\n" for path in speech))
        if not asset:
            _ffmpeg("-f", "concat", "-safe", 1, "-i", playlist,
                    "-af", f"apad=pad_dur={pause}", "-ar", RATE, "-ac", 1, output)
            return
        total = seconds + 1.9 + pause
        filters = (
            f"[0:a]adelay={round(_CUE_LEAD * 1000)},apad,atrim=duration={total}[speech];"
            f"[1:a]volume=0.16,afade=t=in:d=0.4,afade=t=out:st={total - .6}:d=0.6[bed];"
            "[speech][bed]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95"
        )
        _ffmpeg("-f", "concat", "-safe", 1, "-i", playlist, *_music_input(asset),
                "-filter_complex", filters, "-ar", RATE, "-ac", 1, output)
