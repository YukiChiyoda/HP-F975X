#!/usr/bin/env python3
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path


NAME_RE = re.compile(r"^(?:HPIM|EMER)(\d{4})\.(?:mov|mp4|m4v)$", re.I)
VIDEO_EXTS = {".mov", ".mp4", ".m4v"}


def iso_date(value: str) -> str:
    try:
        return dt.date.fromisoformat(value).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError("日期格式应为 YYYY-MM-DD")


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("必须是大于 0 的整数")
    return number


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="按源文件修改日期把 FRONT 行车记录仪片段拼接压缩成每日 MP4。"
    )
    parser.add_argument("input", nargs="?", default="FRONT", help="片段目录，默认 FRONT")
    parser.add_argument("-o", "--output", default="merged", help="输出目录，默认 merged")
    parser.add_argument(
        "--mode",
        choices=("copy", "fast", "small", "hevc"),
        default="fast",
        help="copy 最快不压视频；fast 硬件 H.264；small 软件 H.264 更小但慢；hevc 更小但兼容性稍弱。默认 fast",
    )
    parser.add_argument("--crf", type=int, default=26, help="small 模式 H.264 质量，越小越清晰也越大，默认 26")
    parser.add_argument("--preset", default="medium", help="small 模式 x264 编码预设，默认 medium")
    parser.add_argument("--video-bitrate", default="5000k", help="fast/hevc 模式视频码率，默认 5000k")
    parser.add_argument("--audio-bitrate", default="32k", help="AAC 音频码率，默认 32k")
    parser.add_argument("--date", action="append", type=iso_date, help="只处理指定日期 YYYY-MM-DD，可重复")
    parser.add_argument("--jobs", type=positive_int, default=1, help="并行处理的日期数量，默认 1，建议先试 2")
    parser.add_argument("--all-videos", action="store_true", help="不限制 HPIM/EMER 文件名，读取所有视频扩展名")
    parser.add_argument("--skip-probe", action="store_true", help="不先用 ffprobe 检查，直接交给 ffmpeg")
    parser.add_argument("--decode-check", action="store_true", help="慢速完整试读每个片段，坏片段会跳过")
    parser.add_argument("--overwrite", action="store_true", help="覆盖已存在的输出文件")
    parser.add_argument("--dry-run", action="store_true", help="只打印分组和将要执行的文件，不生成视频")
    return parser.parse_args()


def require_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        print(f"找不到 {name}，请先安装 ffmpeg。", file=sys.stderr)
        sys.exit(2)
    return path


def is_candidate(path: Path, include_all: bool) -> bool:
    if not path.is_file():
        return False
    if include_all:
        return path.suffix.lower() in VIDEO_EXTS
    return bool(NAME_RE.match(path.name))


def sequence_number(path: Path) -> int:
    match = NAME_RE.match(path.name)
    return int(match.group(1)) if match else 999999


def probe_ok(ffprobe: str, path: Path) -> bool:
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=codec_type",
        "-of",
        "csv=p=0",
        str(path),
    ]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if result.returncode == 0 and "video" in result.stdout:
        return True
    msg = result.stderr.strip() or "没有可读取的视频流"
    print(f"跳过坏文件: {path.name} ({msg})", file=sys.stderr)
    return False


def decode_ok(ffmpeg: str, path: Path) -> bool:
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-v",
        "error",
        "-xerror",
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-f",
        "null",
        "-",
    ]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if result.returncode == 0:
        return True
    msg = result.stderr.strip() or "解码失败"
    print(f"跳过坏文件: {path.name} ({msg})", file=sys.stderr)
    return False


def group_clips(input_dir: Path, include_all: bool) -> dict[str, list[Path]]:
    groups: dict[str, list[tuple[float, int, str, Path]]] = defaultdict(list)
    for path in input_dir.iterdir():
        if not is_candidate(path, include_all):
            continue
        mtime = path.stat().st_mtime
        day = dt.datetime.fromtimestamp(mtime).date().isoformat()
        groups[day].append((mtime, sequence_number(path), path.name.lower(), path))

    return {
        day: [item[3] for item in sorted(items)]
        for day, items in sorted(groups.items())
    }


def concat_file_line(path: Path) -> str:
    escaped = str(path.resolve()).replace("'", r"'\''")
    return f"file '{escaped}'\n"


def video_options(args: argparse.Namespace) -> list[str]:
    if args.mode == "copy":
        return ["-c:v", "copy"]
    if args.mode == "fast":
        return [
            "-c:v",
            "h264_videotoolbox",
            "-allow_sw",
            "1",
            "-b:v",
            args.video_bitrate,
            "-pix_fmt",
            "yuv420p",
            "-color_range",
            "tv",
        ]
    if args.mode == "hevc":
        return [
            "-c:v",
            "hevc_videotoolbox",
            "-allow_sw",
            "1",
            "-b:v",
            args.video_bitrate,
            "-tag:v",
            "hvc1",
            "-pix_fmt",
            "yuv420p",
            "-color_range",
            "tv",
        ]
    return [
        "-c:v",
        "libx264",
        "-preset",
        args.preset,
        "-crf",
        str(args.crf),
        "-pix_fmt",
        "yuv420p",
        "-color_range",
        "tv",
    ]


def ffmpeg_log_options(args: argparse.Namespace) -> list[str]:
    if args.jobs > 1:
        return ["-loglevel", "warning", "-nostats"]
    return []


def merge_day(
    ffmpeg: str,
    day: str,
    clips: list[Path],
    output_dir: Path,
    args: argparse.Namespace,
) -> bool:
    output = output_dir / f"front_{day}.mp4"
    if output.exists() and not args.overwrite:
        print(f"已存在，跳过: {output}")
        return True

    fd, temp_name = tempfile.mkstemp(
        prefix=f".{output.stem}.",
        suffix=".tmp.mp4",
        dir=output_dir,
    )
    os.close(fd)
    temp_output = Path(temp_name)
    temp_output.unlink()

    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as list_file:
        list_path = Path(list_file.name)
        for clip in clips:
            list_file.write(concat_file_line(clip))

    try:
        cmd = [
            ffmpeg,
            "-hide_banner",
            *ffmpeg_log_options(args),
            "-y" if args.overwrite else "-n",
            "-fflags",
            "+discardcorrupt",
            "-err_detect",
            "ignore_err",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a?",
            *video_options(args),
            "-c:a",
            "aac",
            "-b:a",
            args.audio_bitrate,
            "-movflags",
            "+faststart",
            str(temp_output),
        ]
        print(f"开始合并 {day}: {len(clips)} 个片段 -> {output}")
        result = subprocess.run(cmd)
        if result.returncode != 0:
            print(f"合并失败: {day}", file=sys.stderr)
            temp_output.unlink(missing_ok=True)
            return False
        temp_output.replace(output)
        first_mtime = clips[0].stat().st_mtime
        os.utime(output, (first_mtime, first_mtime))
        return True
    finally:
        list_path.unlink(missing_ok=True)
        temp_output.unlink(missing_ok=True)


def process_day(
    ffmpeg: str,
    ffprobe: str | None,
    day: str,
    clips: list[Path],
    output_dir: Path,
    args: argparse.Namespace,
) -> bool:
    if not args.skip_probe:
        assert ffprobe is not None
        clips = [clip for clip in clips if probe_ok(ffprobe, clip)]
    if args.decode_check:
        clips = [clip for clip in clips if decode_ok(ffmpeg, clip)]
    if not clips:
        print(f"{day}: 没有可用片段，跳过")
        return True
    return merge_day(ffmpeg, day, clips, output_dir, args)


def main() -> int:
    args = parse_args()
    input_dir = Path(args.input)
    output_dir = Path(args.output)

    if not input_dir.is_dir():
        print(f"输入目录不存在: {input_dir}", file=sys.stderr)
        return 2

    groups = group_clips(input_dir, args.all_videos)
    if args.date:
        wanted_dates = set(args.date)
        groups = {day: clips for day, clips in groups.items() if day in wanted_dates}
        for missing_day in sorted(wanted_dates - set(groups)):
            print(f"没有找到这一天的片段: {missing_day}", file=sys.stderr)

    if not groups:
        print(f"没有找到可处理的视频: {input_dir}", file=sys.stderr)
        return 1

    if args.dry_run:
        for day, clips in groups.items():
            print(f"{day}: {len(clips)} 个")
            for clip in clips:
                when = dt.datetime.fromtimestamp(clip.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                print(f"  {when}  {clip.name}")
        return 0

    ffmpeg = require_tool("ffmpeg")
    ffprobe = None if args.skip_probe else require_tool("ffprobe")
    output_dir.mkdir(parents=True, exist_ok=True)

    if args.jobs == 1 or len(groups) == 1:
        ok = True
        for day, clips in groups.items():
            ok = process_day(ffmpeg, ffprobe, day, clips, output_dir, args) and ok
    else:
        workers = min(args.jobs, len(groups))
        print(f"并行处理 {len(groups)} 天，jobs={workers}")
        ok = True
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(process_day, ffmpeg, ffprobe, day, clips, output_dir, args): day
                for day, clips in groups.items()
            }
            for future in concurrent.futures.as_completed(futures):
                day = futures[future]
                try:
                    day_ok = future.result()
                except Exception as exc:
                    print(f"处理失败: {day} ({exc})", file=sys.stderr)
                    day_ok = False
                ok = day_ok and ok

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
