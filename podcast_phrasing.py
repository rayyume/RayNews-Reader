"""Local Mandarin word boundaries and short expressions repeated in a story."""
from __future__ import annotations

from collections import Counter, defaultdict
from difflib import SequenceMatcher
from functools import cache, wraps
from itertools import groupby
import logging
import re
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread

logger = logging.getLogger(__name__)
_HAN = re.compile(r"[\u3400-\u9fff]+")
# Repeated attribution and time markers separate clauses, even when a
# headline and its first detail use exactly the same wording.
_SEPARATORS = frozenset(
    "表示 宣布 发布 指出 认为 预计 透露 报道 显示 发现 计划 今天 今年 目前 正式 已经 正在 将于 "
    "参观 考察 调研 访问 成立 建设 设立 视察 收购 合作 签约".split()
)
_ORGANIZATION = re.compile(r"(?:股份)?有限(?:责任)?公司|研究(?:中心|院|所)|实验室|试验区|基金会")


def _load_once(factory):
    # functools.cache alone permits concurrent cold misses. A podcast can
    # have up to eight TTS workers, but it needs just one copy of the lexicon.
    load = cache(factory)
    lock = Lock()

    @wraps(factory)
    def get():
        with lock:
            return load()

    return get


@_load_once
def _tokenizer():
    # Never share a mutable user dictionary or read another process’s marshal cache.
    try:
        import jieba

        tokenizer = jieba.Tokenizer()
        with TemporaryDirectory(prefix="raynews-words-") as scratch:
            tokenizer.tmp_dir = scratch
            tokenizer.initialize()
        return tokenizer
    except (ImportError, OSError, ValueError) as exc:
        logger.warning("Podcast segmentation unavailable (%s)", type(exc).__name__)
        return None


@_load_once
def _word_roles():
    """Use the bundled dictionary's POS labels without loading a second tokenizer."""
    tags, nouns, endings = {}, set(), Counter()
    counts = defaultdict(set)
    try:
        with _tokenizer().get_dict_file() as dictionary:
            for line in dictionary:
                word, _, tag = line.split()
                word = word.decode("utf-8")
                if tag in {b"v", b"vn", b"vd", b"a", b"ad", b"d", b"t", b"c", b"p", b"r", b"m", b"q", b"s"}:
                    tags[word] = tag
                elif tag == b"n" and len(word) == 2:
                    nouns.add(word)
                if len(word) == 4 and tag in {b"n", b"l", b"vn", b"nz"}:
                    endings[word[2:]] += 1
                if len(word) == 2 and word[0] in "一两三四五六七八九" and tag in {b"m", b"mq"}:
                    counts[word[1]].add(word[0])
    except (OSError, ValueError) as exc:
        logger.warning("Podcast word labels unavailable (%s)", type(exc).__name__)
        return {}, set(), set()
    # A classifier can also be a noun or verb on its own. Look for repeated
    # numerical uses (一支, 两支, 三支...) rather than trusting its isolated tag.
    classifiers = {c for c, numbers in counts.items()
                   if len(numbers) >= 5 and {"一", "两"} <= numbers}
    classifiers.difference_update("零〇一二两三四五六七八九十百千万亿点年月日时号分")
    # Productive nominal heads recur in several distinct compound nouns.
    return tags, {word for word in nouns if endings[word] >= 5}, classifiers


_warm_lock = Lock()
_started = Event()
_ready = Event()


def warm_lexicon():
    """Start once after publishing audio. Readers never wait on dictionary loading."""
    with _warm_lock:
        if _started.is_set():
            return
        _started.set()

    def load():
        try:
            if _tokenizer() and _word_roles()[0]:
                _ready.set()
        except Exception:
            logger.exception("Could not preheat Mandarin word boundaries")

    try:
        Thread(target=load, name="tts-lexicon", daemon=True).start()
    except RuntimeError:
        _started.clear()


def lexicon_ready():
    return _ready.is_set()


def is_classifier(char):
    return _tokenizer() is not None and char in _word_roles()[2]


def starts_nominal(text):
    """Recognize a substantive continuation without splitting a verb or a particle."""
    if not (tokenizer := _tokenizer()) or not (roles := _word_roles()[0]):
        return False
    word = next(tokenizer.cut(text, HMM=False), "")
    # The lexicon also lists verb-object collocations such as 提高效率
    # as a single noun. Avoid treating a following predicate as a modifier.
    return (len(word) >= 2 and word not in roles and word not in _SEPARATORS
            and roles.get(word[:2]) not in {b"v", b"vd"} and bool(tokenizer.FREQ.get(word)))


def intact_counts(text):
    """Return ends of multi-digit numerals already tokenized without a classifier."""
    tokenizer = _tokenizer()
    if not tokenizer:
        return set()
    return {end for word, _, end in tokenizer.tokenize(text) if len(word) > 1 and word.isnumeric()}


def _compounds(tokenizer, text):
    """Recognize short noun groups in context, stopping at clause and predicate boundaries."""
    if len(text) < 4:
        return
    roles, heads, _ = _word_roles()
    if not roles:
        return
    tokens = list(tokenizer.tokenize(text))
    # A noun preceding an attribute, e.g. 材料 / 耐久性. A governing verb
    # like 提高 is separate even if its object ends in the same suffix.
    for i, ((modifier, start, _), (head, _, end)) in enumerate(zip(tokens, tokens[1:])):
        following = tokens[i+2][0] if i+2 < len(tokens) else ""
        if (2 <= len(modifier) <= 4 and modifier not in roles and modifier not in _SEPARATORS
                and tokenizer.FREQ.get(modifier) and 3 <= len(head) <= 5 and head.endswith("性")):
            yield start, end
        elif (len(modifier) == 2 and roles.get(modifier) == b"vn" and head in heads
              and (len(following) <= 1 or roles.get(following) in {b"v", b"vd", b"d", b"ad"})):
            # A nominalized activity followed by a head noun, bounded by
            # the predicate or end of the group. Avoid extending into objects.
            yield start, end
    edges = {left: i for i, (_, left, _) in enumerate(tokens)}
    for suffix in _ORGANIZATION.finditer(text):
        if suffix.start() not in edges:
            continue
        start = suffix.start()
        for word, left, right in reversed(tokens[:edges[start]]):
            if len(word) < 2 or word in _SEPARATORS or suffix.end()-left > 16:
                break
            # The HMM may attach a preposition to an unfamiliar name. A
            # dictionary match such as 和田 takes precedence over this guess.
            if len(word) >= 3 and not tokenizer.FREQ.get(word) and word[0] in "由在向与从和对为的":
                start = left + 1
                break
            # A registered company may end in a business activity, e.g.
            # 制造 / 有限公司. Avoid extending through other actions.
            industry = right == suffix.start() and (suffix[0].endswith("公司")
                                                    or suffix[0].startswith("研究") and left >= 4)
            name = suffix.start()-right >= 4 and left > 0 and text[left-1] == "的"
            if roles.get(word) not in (None, b"vn") and not (roles[word] == b"v" and (industry or name)):
                break
            start = left
        if start < suffix.start():
            yield start, suffix.end()


def lexical_spans(text, reserved):
    """Tokenize between author-specified terms, dates and measurements."""
    tokenizer = _tokenizer()
    if not tokenizer:
        return
    start = 0
    for stop, following in [*reserved, (len(text), len(text))]:
        for run in _HAN.finditer(text, start, stop):
            if len(run[0]) < 2:
                continue
            compounds = list(_compounds(tokenizer, run[0]))
            # Resolve nested names before adding individual dictionary words.
            covered = set()
            for left, right in sorted(compounds, key=lambda pair: pair[0]-pair[1]):
                if covered.isdisjoint(range(left, right)):
                    covered.update(range(left, right))
                    yield run.start() + left, run.start() + right
            # A guessed out-of-vocabulary pair alone is too weak to justify
            # editing audio. Retain HMM guesses for repeated names below.
            for word, left, right in tokenizer.tokenize(run[0], HMM=False):
                if len(word) >= 2 and len(set(word)) > 1 and covered.isdisjoint(range(left, right)):
                    yield run.start() + left, run.start() + right
        start = following


def compound_breaks(text, spans):
    """An internal boundary between two whole words can carry a short breath."""
    tokenizer = _tokenizer()
    if not tokenizer:
        return set()
    breaks = set()
    for left, right in spans:
        term = text[left:right]
        if len(term) < 4 or not _HAN.fullmatch(term):
            continue
        pieces = [(i, j) for word, i, j in tokenizer.tokenize(term, mode="search", HMM=False)
                  if len(word) >= 2]
        starts = {i for i, _ in pieces}
        breaks.update(left + j for _, j in pieces if j in starts)
    return breaks


def recurring_terms(headline, body):
    """Match complete tokens, without joining across clauses or single-character glue."""
    if not headline or not body or not (tokenizer := _tokenizer()):
        return []
    title = tokenizer.lcut(headline)
    detail = tokenizer.lcut(body)
    terms = []

    def content(word):
        return len(word) >= 2 and word not in _SEPARATORS and bool(_HAN.fullmatch(word))

    for i, _, size in SequenceMatcher(None, title, detail, autojunk=False).get_matching_blocks():
        for eligible, block in groupby(title[i:i+size], content):
            words = list(block)
            if eligible and 2 <= len(words) <= 4 and sum(map(len, words)) <= 12:
                terms.append("".join(words))
    return terms[:3]
