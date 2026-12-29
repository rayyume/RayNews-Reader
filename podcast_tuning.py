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
from podcast_phrasing import compound_breaks
from podcast_preparation import _COUNTERS, protected_spans
from speech_rules import _NUMBER, _RATE, _WIDTH, _number, _ratio
from tts_service import voice_authorization

logger = logging.getLogger(__name__)
_TOKEN = re.compile(rf"(?:(?<![a-z0-9])[+−-])?{_NUMBER}[%％‰‱]?|[a-z]+|[\u3400-\u9fff]", re.I)
_NUMBER_CHARS = "零〇一二两三四五六七八九十百千万亿点"
_DIGITS = r"[零〇一二两三四五六七八九十百千万亿0-9]"
_AMOUNT = re.compile(rf"[正负]?(?:[百千万]分之)?{_DIGITS}+(?:点{_DIGITS}+)?")
_LIMIT = 512 * 1024


def _recognize(config, path, seconds, timeout):
    url = validate_ai_endpoint_base_url(config["endpoint"]).rstrip("/") + "/audio/transcriptions"
    with path.open("rb") as wav, safe_post(
        url, headers={"Authorization": voice_authorization(config)},
        data={"model": config["model"], "response_format": "verbose_json",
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
        raise ValueError("ASR 请求失败，请检查服务地址、网络和所选模型") from exc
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
    text = text.translate(_WIDTH).replace("壹", "一").replace("幺", "一")
    chars, refs = [], []
    for m in _TOKEN.finditer(text):
        value = m[0].lower()
        if value[0] in "0123456789+−-" and len(value) <= 24:
            ratio = value[-1] in _RATE
            digits = (value[:-1] if ratio else value).replace(",", "")
            year = len(digits) == 4 and text[m.end():].startswith("年")
            spoken = _number(digits, digit_sequence=year)
            if reference and len(digits) >= 2 and digits.isdigit() and not ratio:
                serial = _number(digits, digit_sequence=True)
                if spoken not in reference and serial in reference:
                    spoken = serial
            value = _ratio(digits, value[-1]) if ratio else spoken
        chars.append(value)
        refs.extend([(offsets[m.start()], offsets[m.end()-1])] * len(value))
    return re.sub(rf"两(?=[百千万亿]|{_COUNTERS})", "二", "".join(chars)), refs


def _transcript(text, words):
    original, source = _normalize(text, range(len(text)))
    heard, target = _normalize("".join(w["word"] for w in words),
                               [i for i, w in enumerate(words) for _ in w["word"]], original)
    return original, source, heard, target


def number_cues(text, words):
    """Locate unresolved differences, using the onset of the whole value for playback."""
    original, _, heard, target = _transcript(text, words)
    if not target or _AMOUNT.findall(original) == _AMOUNT.findall(heard):
        return ()
    expected = [m.span() for m in _AMOUNT.finditer(original)]
    actual = [m.span() for m in _AMOUNT.finditer(heard)]
    starts = set()
    for op, i, j, x, y in SequenceMatcher(None, original, heard, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        begin = next((a for a, b in actual if a < y and x < b), None)
        if begin is None:
            if not any(a < j and i < b for a, b in expected):
                continue
            # For a missing number use a real neighboring timestamp. An ITN
            # number with a single timestamp is never split into fake onsets.
            begin = next((a for a, b in actual if a <= x <= b), min(x, len(heard)-1))
        starts.add(words[target[begin][0]]["start"])
    return tuple(sorted(starts))


def _same_syllables(expected, heard):
    """Tone-insensitive alignment only. Never conflate quantities such as 一 and 亿."""
    if (any(c in _NUMBER_CHARS for c in expected + heard)
            or not re.fullmatch(r"[\u3400-\u9fff]+", expected + heard)):
        return False
    # Load the pronunciation dictionary only in workers reviewing ASR differences.
    try:
        from pypinyin import lazy_pinyin
    except ImportError:
        return False
    return lazy_pinyin(expected) == lazy_pinyin(heard)


def _matching_context(original, heard, i, j, x, y):
    """Look past one nearby homophone, keeping two literal anchors on each side."""
    def anchored(l, r, a, b):
        return (min(l, a) >= 2 and min(len(original)-r, len(heard)-b) >= 2
                and original[l-2:l] == heard[a-2:a] and original[r:r+2] == heard[b:b+2])

    if anchored(i, j, x, y):
        return True
    # Two spelling differences separated by one matching syllable, such
    # as 那前数 / 纳前述, are separate opcodes. Check the entire short run.
    if j-i <= 2:
        for left, right in ((2, 0), (0, 2)):
            if (anchored(i-left, j+right, x-left, y+right)
                    and _same_syllables(original[i-left:j+right], heard[x-left:y+right])):
                return True
    return False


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
                  if strong and end-start >= max(.34 / speed, typical * 2)]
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


def _anchored_gap(left, right, rate, first, second):
    """Different recognizers report a phone end or extend it to the next onset."""
    start, before, after = first["start"], first["end"], second["start"]
    begin, end = left / rate, right / rate
    middle = (begin + end) / 2
    if before - .06 <= begin and end <= after + .15 and before <= middle <= after + .025:
        return True
    # With contiguous timestamps a gap sits *inside* the preceding token.
    # Require two single-character onsets straddling the actual quiet frames.
    # Never distribute a word's or an ITN number's duration among its characters.
    return (after - before <= .02 and start + .035 <= begin <= start + .35
            and abs(after - end) <= .15 and middle <= after + .025
            and all(re.fullmatch(r"[\u3400-\u9fff]", w["word"].strip()) for w in (first, second)))


def analyze(text, words, hints, gaps, rate, speed, *, path=None, issues=None):
    """Align in transcript order. Only waveform-confirmed silence is editable."""
    original, source, heard, target = _transcript(text, words)
    if not original or not heard or len(heard) > 1024:
        return None
    match = SequenceMatcher(None, original, heard, autojunk=False)
    score = match.ratio()
    if score < .72:
        return None
    spans = protected_spans(text, hints)
    protected = {k for start, end in spans for k in range(start+1, end)}
    soft = compound_breaks(text, spans)
    safe = set()
    retry = None
    anchors = {}
    for op, i, j, x, y in match.get_opcodes():
        if op != "equal":
            # A spelling-only substitution is weak evidence in Mandarin.
            # Spend the retry budget on changed counts, insertions and omissions.
            changed_count = any(c in _NUMBER_CHARS for c in original[i:j] + heard[x:y])
            interior = 1 < i and j < len(original)-1
            # A count or rate at a sentence edge often carries the headline
            # fact. A well-aligned remaining sentence still warrants a retry.
            if (retry is None and i < len(source) and max(j-i, y-x) <= 4 and score >= .85
                    and ((interior and (changed_count or j-i != y-x))
                         or (changed_count and score >= .90 and max(i, len(original)-j) >= 5))):
                retry = source[i][0]
            # Homophones are frequent in names. Keep timestamps for short
            # one-to-one substitutions only with matching context on both sides.
            if not (op == "replace" and j-i == y-x <= 4
                    and _matching_context(original, heard, i, j, x, y)):
                continue
            if not _same_syllables(original[i:j], heard[x:y]):
                # A changed word with strong surrounding evidence can merit a
                # retry. Do not transfer its timestamps to the expected word.
                if (retry is None and score >= .90 and j-i >= 2
                        and re.fullmatch(r"[\u3400-\u9fff]+", original[i:j]+heard[x:y])
                        and any(source[k][0] in protected for k in range(i+1, j))):
                    retry = source[i][0]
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
        # A long pause after a subject or before a new clause is often correct.
        # Do not edit it unless it falls *inside* a protected expression.
        # A date or range belongs in one request, with room to breathe
        # between its components. Respect provider-only soft breaks too.
        strong = (right in protected and left + 1 == right
                  and not (text[left] in "年月日" and text[right] in _NUMBER_CHARS + "星期第")
                  and text[left] not in "至到" and text[right] not in "至到")
        minimum = (.18 if right in soft else .13) / speed
        found = False
        for l, r in gaps if strong else ():
            if (r-l)/rate >= minimum and _anchored_gap(l, r, rate, words[a], words[b]):
                safe.add((l, r))
                found = True
                if issues is not None and (r-l)/rate >= .18/speed:
                    issues.append((right, "linked_pause"))
        if (not found and re.fullmatch(r"[\u3400-\u9fff]{2}", original[k-1:k+1])
                and all(len(w["word"].strip()) == 1 for w in (words[a], words[b]))):
            boundaries.append((right, words[a]["start"], words[b]["start"], strong))
    if path and issues is not None:
        issues.extend(_prosody(path, boundaries, speed))
    return sorted(safe), retry, score


def confirms_repair(text, issues, words, speed):
    """A missing timestamp on the second pass must not look like a repair."""
    expected, source, heard, target = _transcript(text, words)
    if heard != expected:
        return False
    # Map the original fault through normalized character positions. Soft
    # spaces or punctuation in the alternative may shift its string indices.
    positions = {p: k for k, (p, _) in enumerate(source)}
    for position, _ in issues:
        k = positions.get(position)
        if not k:
            return False
        left, right = target[k-1][1], target[k][0]
        if left + 1 != right or words[right]["start"] - words[left]["start"] > .45 / speed:
            return False
    return True


def variants(text, position, hints):
    """Move soft breaks to the edges of the affected word without changing facts."""
    spans = protected_spans(text, hints)
    starts, ends = {l for l, _ in spans}, {r for _, r in spans}
    cuts = {p for p in range(1, len(text)) if re.fullmatch(r"[\u3400-\u9fff]{2}", text[p-1:p+1])
            and (text[p] not in "的地得了着过吗呢吧" or p in starts)
            and (text[p-1] not in "将由被把为向从在对给" or p in ends)
            and not any(l < p < r for l, r in spans)}
    term = next(((l, r) for l, r in spans if l <= position < r), None)
    if term and any(p in cuts for p in term):
        left, right = term
        cut = right if right in cuts else left
        yield text[:cut] + " " + text[cut:]
        if left in cuts and right in cuts:
            yield text[:left] + " " + text[left:right] + " " + text[right:]
            return
        cuts.remove(cut)
    elif cuts:
        cut = min(cuts, key=lambda p: (abs(position-p), p < position))
        yield text[:cut] + " " + text[cut:]
        cuts.remove(cut)
    punctuation = [m.start() for m in re.finditer("[，；]", text) if 3 <= m.start() < len(text)-3]
    if punctuation:
        cut = min(punctuation, key=lambda p: abs(position-p))
        yield text[:cut] + ("；" if text[cut]=="，" else "，") + text[cut+1:]
    elif cuts:
        other = min(cuts, key=lambda p: (abs(position-p), p < position))
        yield text[:other] + " " + text[other:]


class SpeechReview:
    """One sequential queue and time budget across assembly passes of a job."""
    def __init__(self, config):
        self.config = config
        self.cache = {}
        self.decisions = {}
        self.shortened = set()
        self.remaining = 480.
        self.failures = 0
        self.stats = dict(pitch_stress=0, drawn_out=0, linked_pause=0, checked=0, unavailable=0, skipped=0,
                          unaligned=0, mismatches=0, flagged=0, retried=0, replaced=0,
                          budget_skipped=0, shortened=0)

    def recognize(self, path, seconds):
        if path in self.cache:
            return self.cache[path]
        if self.failures >= 2 or self.remaining < 1 or seconds > 60:
            self.stats["skipped"] += 1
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
