"""Optional speech review. Recognition locates candidates but never supplies narration."""
from __future__ import annotations

from array import array
from difflib import SequenceMatcher
import math
from statistics import median
import sys
import wave
import json
import logging
import os
import re
import time

from ai_service import validate_ai_endpoint_base_url
from network_safety import safe_post
from speech_rules import _number
from tts_service import voice_authorization

logger = logging.getLogger(__name__)
_TOKEN = re.compile(r"[0-9]+(?:\.[0-9]+)?[%％]?|[a-z]+|[\u3400-\u9fff]", re.I)
_NUMBER_CHARS = "零〇一二两三四五六七八九十百千万亿点"
_NUMERIC = _NUMBER_CHARS + "年月日时分秒"
_LIMIT = 512 * 1024


def _recognize(config, path, seconds, timeout):
    url = validate_ai_endpoint_base_url(config["endpoint"]).rstrip("/") + "/audio/transcriptions"
    with path.open("rb") as wav, safe_post(
        url, headers={"Authorization": voice_authorization(config)},
        data={"model": "sensevoice", "response_format": "verbose_json",
              "timestamp_granularities[]": "word", "language": "zh"},
        files={"file": ("speech.wav", wav, "audio/wav")},
        stream=True, max_redirects=0, timeout=(min(5, timeout), timeout),
        allow_private=os.getenv("AI_ALLOW_PRIVATE_ENDPOINTS", "").lower() in {"1", "true", "yes", "on"},
    ) as response:
        response.raise_for_status()
        body = bytearray()
        for block in response.iter_content(16384):
            body.extend(block)
            if len(body) > _LIMIT:
                raise ValueError("Oversized recognition response")
    words = json.loads(body)["words"]
    if not isinstance(words, list) or not 1 <= len(words) <= 1024:
        raise ValueError("Missing timestamps")
    end = 0
    for row in words:
        start, stop, word = row["start"], row["end"], row["word"]
        if (not isinstance(word, str) or not 1 <= len(word) <= 80
                or type(start) not in (int, float) or type(stop) not in (int, float)
                or not end <= start < stop <= seconds + .08):
            raise ValueError("Invalid word interval")
        end = stop
    return words


def probe_recognition(config, path, text):
    with wave.open(str(path), "rb") as wav:
        seconds = wav.getnframes() / wav.getframerate()
    try:
        words = _recognize(config, path, seconds, 20)
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError("ASR 响应无效，请检查是否支持逐字时间戳") from exc
    except Exception as exc:
        if getattr(getattr(exc, "response", None), "status_code", None) in (401, 403):
            raise ValueError("ASR 鉴权失败，请检查 API 密钥和模型权限") from exc
        raise ValueError("ASR 请求失败，请检查服务地址、网络和 sensevoice 模型") from exc
    # Sentence-level segments disguised as words cannot anchor phrase edits.
    tokens = ["".join(_TOKEN.findall(row["word"])) for row in words]
    heard = "".join(tokens)
    expected = "".join(_TOKEN.findall(text))
    if SequenceMatcher(None, expected, heard).ratio() < .72:
        raise ValueError("ASR 转写与测试短句不匹配，请检查中文识别能力")
    if sum(bool(t) for t in tokens) < len(expected) * .6 or max(map(len, tokens)) > 4:
        raise ValueError("ASR 时间戳粒度过粗，请启用中文逐字时间戳")
    if words[-1]["end"] - words[0]["start"] < seconds * .35:
        raise ValueError("ASR 时间戳覆盖过短，请检查时间单位是否为秒")
    return len(words)


def _normalize(text, offsets, reference=""):
    """Expand ITN numbers as a group. Never fabricate times for individual digits."""
    chars, refs = [], []
    for m in _TOKEN.finditer(text):
        value = m[0].lower()
        if value[0].isdigit() and len(value) <= 12:
            year = len(value) == 4 and text[m.end():].startswith("年")
            percent = value.endswith(("%", "％"))
            digits = value.rstrip("%％")
            spoken = _number(digits, digit_sequence=year)
            if reference and len(digits) >= 2 and "." not in digits:
                serial = _number(digits, digit_sequence=True)
                if spoken not in reference and serial in reference:
                    spoken = serial
            value = ("百分之" if percent else "") + spoken
        chars.append(value)
        refs.extend([(offsets[m.start()], offsets[m.end()-1])] * len(value))
    return re.sub("两(?=[百千万亿])", "二", "".join(chars)), refs


def _voicing(samples, index):
    """Estimate F0 and energy on 40 ms of 6 kHz PCM. Reject unvoiced windows."""
    frame = samples[index:index+240]
    if len(frame) < 240:
        return None
    mean = sum(frame) / 240
    frame = [v - mean for v in frame]
    energy = sum(v*v for v in frame)
    if energy < 240 * 160**2:
        return None
    # Prefer the first strong periodic peak to avoid octave errors.
    scores = []
    for lag in range(13, 69):
        a, b = frame[:-lag], frame[lag:]
        power = sum(v*v for v in a) * sum(v*v for v in b)
        scores.append(sum(x*y for x,y in zip(a,b)) / math.sqrt(power) if power else 0)
    threshold = max(.72, .93 * max(scores))
    for k in range(1, len(scores)-1):
        if scores[k] >= threshold and scores[k-1] < scores[k] >= scores[k+1]:
            return 6000 / (13+k), 10 * math.log10(energy / 240)
    return None


def _prosody(path, boundaries, speed):
    """Require a local timing outlier and acoustic evidence within a linked phrase."""
    if len(boundaries) < 4:
        return []
    typical = median(t2-t1 for _, t1, t2, _ in boundaries)
    candidates = [(pos, start, end) for pos, start, end, strong in boundaries
                  if strong and end-start >= max(.30 / speed, typical * 1.65)]
    if not candidates:
        return []
    with wave.open(str(path), 'rb') as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (24000, 1, 2):
            return []
        samples = array('h', wav.readframes(wav.getnframes()))
    if sys.byteorder == "big":
        samples.byteswap()
    pcm = samples[::4]
    issues = []
    for pos, start, end in candidates:
        left, right = round(start * 6000), round(end * 6000)
        def voiced(index):
            return next((v for d in (180, 0, 360) if (v := _voicing(pcm, index+d))), None)
        first, second = voiced(left), voiced(right)
        if not first or not second:
            continue
        jump = abs(12 * math.log2(first[0] / second[0]))
        emphasis = abs(first[1] - second[1])
        # Do not shorten voiced sounds. Flag for an alternate synthesis only.
        if jump > 6 and emphasis > 7:
            issues.append((pos, "pitch_stress"))
        elif end-start > 2.1 * typical and _voicing(pcm, (left+right)//2):
            issues.append((pos, "drawn_out"))
    return issues


def analyze(text, words, hints, gaps, rate, speed, *, path=None, issues=None):
    """Align in transcript order. Only waveform-confirmed silence is editable."""
    original, source = _normalize(text, range(len(text)))
    heard, target = _normalize("".join(w["word"] for w in words),
                               [i for i, w in enumerate(words) for _ in w["word"]], original)
    if not original or not heard or len(heard) > 1024:
        return None
    match = SequenceMatcher(None, original, heard, autojunk=False)
    score = match.ratio()
    if score < .72:
        return None
    protected = set()
    for phrase in hints:
        for m in re.finditer(re.escape(phrase), text):
            protected.update(range(m.start()+1, m.end()))
    safe = set()
    retry = None
    anchors = {}
    for op, i, j, x, y in match.get_opcodes():
        if op != "equal":
            # A spelling-only substitution is weak evidence in Mandarin.
            # Spend the retry budget on changed counts, insertions and omissions.
            changed_count = any(c in _NUMBER_CHARS for c in original[i:j])
            if (retry is None and 1 < i and j < len(original)-1 and max(j-i, y-x) <= 4
                    and score >= .85 and (changed_count or j-i != y-x)):
                retry = source[i][0]
            # Homophones are frequent in names. Keep timestamps for short
            # one-to-one substitutions only with matching context on both sides.
            if not (op == "replace" and j-i == y-x <= 2 and min(i,x) >= 2
                    and min(len(original)-j, len(heard)-y) >= 2
                    and original[i-2:i] == heard[x-2:x] and original[j:j+2] == heard[y:y+2]
                    and re.fullmatch(r"[\u3400-\u9fff]+", original[i:j]+heard[x:y])):
                continue
        for k in range(i,j):
            anchors[k] = target[x+k-i]
    boundaries = []
    for k in range(1, len(original)):
        if k not in anchors or k-1 not in anchors:
            continue
        left, right = source[k-1][1], source[k][0]
        if left >= right or text[left+1:right].strip():
            continue
        a, b = anchors[k-1][1], anchors[k][0]
        if b != a+1:
            continue
        before, after = words[a]["end"], words[b]["start"]
        strong = right in protected or all(c in _NUMERIC for c in original[k-1:k+1])
        minimum = (.13 if strong else .23) / speed
        found = False
        for l, r in gaps:
            if ((r-l)/rate >= minimum and before-.06 <= l/rate and r/rate <= after+(.15 if strong else .09)
                    and before <= (l+r)/(2*rate) <= after):
                safe.add((l, r))
                found = True
                if issues is not None and right in protected and (r-l)/rate >= .18/speed:
                    issues.append((right, "linked_pause"))
        if not found and re.fullmatch(r"[\u3400-\u9fff]{2}", original[k-1:k+1]):
            boundaries.append((right, words[a]["start"], after, strong))
    if path and issues is not None:
        issues.extend(_prosody(path, boundaries, speed))
    return sorted(safe), retry, score


def variants(text, position, hints):
    """Try phrase grouping, then a different breath at an existing punctuation mark."""
    spans = [(m.start(), m.end()) for phrase in hints for m in re.finditer(re.escape(phrase), text)]
    spans += [m.span() for m in re.finditer(f"[{_NUMERIC}]+", text)]
    cuts = [p for p in range(1, len(text)) if re.fullmatch(r"[\u3400-\u9fff]{2}", text[p-1:p+1])
            and not any(l < p < r for l,r in spans)]
    if cuts:
        # A soft boundary after the whole term is less likely to detach
        # the object from its governing verb than one just before it.
        ends = [r for l,r in spans if l < position < r and r in cuts]
        cut = max(ends) if ends else min(cuts, key=lambda p: (abs(position-p), p < position))
        yield text[:cut] + " " + text[cut:]
    punctuation = [m.start() for m in re.finditer("[，；]", text) if 3 <= m.start() < len(text)-3]
    if punctuation:
        cut = min(punctuation, key=lambda p: abs(position-p))
        yield text[:cut] + ("；" if text[cut]=="，" else "。") + text[cut+1:]
    elif len(cuts) > 1:
        other = min((p for p in cuts if p != cut), key=lambda p: abs(position-p))
        yield text[:other] + " " + text[other:]


class SpeechReview:
    """One sequential queue and time budget across assembly passes of a job."""
    def __init__(self, config):
        self.config = config
        self.cache = {}
        self.decisions = {}
        self.remaining = 480.
        self.failures = 0
        self.stats = dict(pitch_stress=0, drawn_out=0, linked_pause=0, checked=0, unavailable=0,
                          mismatches=0, retried=0, replaced=0, shortened=0)

    def recognize(self, path, seconds):
        if path in self.cache:
            return self.cache[path]
        if self.failures >= 2 or self.remaining < 1 or seconds > 60:
            return None
        started = time.monotonic()
        try:
            words = _recognize(self.config, path, seconds, min(20, self.remaining))
        except Exception as exc:
            # This optional service must not affect system AI health or publication.
            logger.warning("Podcast recognition skipped (%s)", type(exc).__name__)
            self.stats["unavailable"] += 1
            self.failures += 1
            return None
        finally:
            self.remaining -= time.monotonic() - started
        self.failures = 0
        self.stats["checked"] += 1
        self.cache[path] = words
        return words
