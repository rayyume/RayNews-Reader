#!/usr/bin/env python3
"""Print podcast TTS requests offline, or render a private Mandarin listening test."""

import argparse
from datetime import date
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from podcast_audio import AudioError, PodcastAudio, _speech_parts, inspect_audio
from podcast_jobs import PodcastError, PodcastJobs
from podcast_preparation import prepare_spoken, story_phrasing
from podcast_script import WEEKDAYS, compose
from tts_service import DEFAULT_CONFIG, _merge_config


# Synthetic regression lines, not a digest or an edition for publication.
SAMPLES = (
    "一名男子拨打911报警。",
    "机场于27日6时至12时停航6小时。",
    "2名乘客获救，另有7人送医。",
    "去年10个AI项目已经落地。",
    "报告日期为20261227。方向性判断，盈亏比为1.71倍。",
    "原来的税率是20%到45%。调整后的税率下限为24%，上限为49%。",
    "最初符合临床最低安全标准的建议占95.6%。用户持续反驳后，出现安全失误的对话占82.6%。",
    "2022年，头部主播的成交额占比达到26.66%。到了2025年，占比降到10.66%。",
    "新能源电池的生产成本持续下降。",
    "一项涉及城市生态系统的新研究引起讨论。",
    "位于南湾的“远航智能装备研究中心”正式成立。",
    "共有31名代表在会议上发言。",
    "中国科学院发布了最新的研究成果。",
    "项目完成后，每年可节省100万元。",
)


def sample_segments(day, control=False, samples=SAMPLES):
    intro = compose({}, {}, {}, day, {})[0][1]
    samples = list(samples)
    if control:
        samples.append(f"星期{WEEKDAYS[day.weekday()]}。")
    segments = [intro]
    for index, text in enumerate(samples, 1):
        spoken = prepare_spoken(text)
        segments.append({"key": f"article-{index}", "text": text, "spoken": spoken,
                         "phrasing": story_phrasing(text, spoken, (), {}, "expand")})
    return segments


def preview(config, segments, output=None, *, asr=None, baseline=None):
    with TemporaryDirectory(prefix="raynews-podcast-preview-") as scratch:
        directory = Path(scratch)
        engine = PodcastAudio(directory, {"assets": {}}, config)
        for segment in segments:
            for part in _speech_parts(segment):
                print(segment["key"], engine._provider_text(part))
        if output is None:
            return
        paths = engine.segments(directory, segments, lambda *_: None)
        # Both outputs use the same first synthesis and the normal mixer.
        # The baseline includes RayNews' standard local silence pass.
        def export(destination):
            target = directory / "preview.mp3"
            result = engine.assemble(directory, target, segments, paths)
            inspect_audio(target, decode=True)
            with destination.open("xb") as dest:
                dest.write(target.read_bytes())
            print(destination, result["duration"], "s", result["loudness"])
            print(json.dumps(result["timing"], ensure_ascii=False))

        if baseline:
            export(baseline)
        if asr:
            engine.enable_review(asr)
        export(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", type=date.fromisoformat, default=date(2026, 12, 28), help="播报日期 YYYY-MM-DD")
    parser.add_argument("--input", type=Path, help="用本地 UTF-8 文本替换内置示例，每行一条新闻，保留片头")
    parser.add_argument("--weekday-control", action="store_true", help="在最后追加单独朗读的星期作为对照")
    parser.add_argument("--tts-config", type=Path, help="本地 TTS 配置 JSON，和 --output 一起指定才调用语音服务")
    parser.add_argument("--asr-config", type=Path, help="将未混音人声发到指定 ASR 服务复核，默认关闭")
    parser.add_argument("--baseline-output", type=Path, help="用同一批首轮人声另存关闭 ASR 的 MP3 对照，需 --asr-config")
    parser.add_argument("--output", type=Path, help="输出 MP3 文件，不覆盖已有文件")
    args = parser.parse_args()
    if bool(args.output) != bool(args.tts_config):
        parser.error("请同时提供 --tts-config 和 --output")
    if args.asr_config and not args.output:
        parser.error("复核需要同时指定 --tts-config 和 --output")
    if args.baseline_output and not args.asr_config:
        parser.error("对照输出需要 --asr-config")
    samples = SAMPLES
    if args.input:
        try:
            lines = args.input.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeError):
            parser.error("无法读取口播稿，请指定 UTF-8 文本文件")
        samples = [line.strip() for line in lines if line.strip()]
        if not samples:
            parser.error("口播稿中没有新闻内容")
    config, asr = DEFAULT_CONFIG, None
    if args.output:
        for path in (args.output, args.baseline_output):
            if path and (path.suffix.lower() != ".mp3" or path.exists() or not path.parent.is_dir()):
                parser.error("请在已有目录中指定一个新的 MP3 文件名")
        if args.baseline_output and args.baseline_output.resolve() == args.output.resolve():
            parser.error("请为对照和调优版本分别指定输出文件")
        try:
            data = json.loads(args.tts_config.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                parser.error("配置必须是 JSON 对象")
            data.pop("revision", None)
            config = _merge_config({**data, "enabled": True}, DEFAULT_CONFIG)
        except (OSError, ValueError):
            parser.error("无法读取或验证本地 TTS 配置，请检查文件和语音设置")
    if args.asr_config:
        try:
            data = json.loads(args.asr_config.read_text(encoding="utf-8"))
            endpoint, key, model = PodcastJobs.validate_asr_settings(data)
            if not key:
                parser.error("本地 ASR 配置需要 API 密钥")
            asr = {"endpoint": endpoint, "model": model, "auth_type": "authorization",
                   "authorization": "Bearer " + key}
        except (OSError, ValueError, PodcastError):
            parser.error("无法读取或验证本地 ASR 配置，请检查 endpoint、api_key 和 model")
    try:
        preview(config, sample_segments(args.day, args.weekday_control, samples), args.output,
                asr=asr, baseline=args.baseline_output)
    except (AudioError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
