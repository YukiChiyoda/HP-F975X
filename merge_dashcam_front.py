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
import threading
import time
from collections import defaultdict
from pathlib import Path


NAME_RE = re.compile(r"^(?:HPIM|EMER)(\d{4})\.(?:mov|mp4|m4v)$", re.I)
VIDEO_EXTS = {".mov", ".mp4", ".m4v"}
PRINT_LOCK = threading.Lock()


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


def positive_float(value: str) -> float:
    number = float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("必须是大于 0 的数字")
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
    parser.add_argument("--progress-interval", type=positive_float, default=5.0, help="进度打印间隔秒数，默认 5")
    parser.add_argument("--no-progress", action="store_true", help="不解析 ffmpeg 进度，只显示 ffmpeg 原始输出")
    parser.add_argument("--all-videos", action="store_true", help="不限制 HPIM/EMER 文件名，读取所有视频扩展名")
    parser.add_argument("--skip-probe", action="store_true", help="不先用 ffprobe 检查，直接交给 ffmpeg")
    parser.add_argument("--decode-check", action="store_true", help="慢速完整试读每个片段，坏片段会跳过")
    parser.add_argument("--overwrite", action="store_true", help="覆盖已存在的输出文件")
    parser.add_argument("--dry-run", action="store_true", help="只打印分组和将要执行的文件，不生成视频")
    return parser.parse_args()


def log(message: str, *, file: object = sys.stdout) -> None:
    with PRINT_LOCK:
        print(message, file=file, flush=True)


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
    log(f"跳过坏文件: {path.name} ({msg})", file=sys.stderr)
    return False


def probe_duration(ffprobe: str, path: Path) -> float | None:
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if result.returncode != 0:
        return None
    try:
        duration = float(result.stdout.strip())
    except ValueError:
        return None
    return duration if duration > 0 else None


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
    log(f"跳过坏文件: {path.name} ({msg})", file=sys.stderr)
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
    if not args.no_progress:
        return [
            "-loglevel",
            "warning",
            "-nostats",
            "-stats_period",
            str(args.progress_interval),
            "-progress",
            "pipe:1",
        ]
    if args.jobs > 1:
        return ["-loglevel", "warning", "-nostats"]
    return []


def parse_ffmpeg_time(value: str) -> float | None:
    if value == "N/A":
        return None
    parts = value.split(":")
    if len(parts) != 3:
        return None
    try:
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = float(parts[2])
    except ValueError:
        return None
    return hours * 3600 + minutes * 60 + seconds


def parse_ffmpeg_speed(value: str) -> float | None:
    if not value.endswith("x"):
        return None
    try:
        speed = float(value[:-1])
    except ValueError:
        return None
    return speed if speed > 0 else None


def format_seconds(seconds: float | None) -> str:
    if seconds is None:
        return "--:--:--"
    seconds = max(0, int(round(seconds)))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def total_duration(ffprobe: str | None, clips: list[Path]) -> float | None:
    if ffprobe is None:
        return None
    total = 0.0
    for clip in clips:
        duration = probe_duration(ffprobe, clip)
        if duration is None:
            return None
        total += duration
    return total if total > 0 else None


def progress_message(
    day: str,
    out_seconds: float,
    total_seconds: float | None,
    speed_text: str | None,
    done: bool,
) -> str:
    if total_seconds:
        percent = 100.0 if done else min(out_seconds / total_seconds * 100, 99.9)
        speed = parse_ffmpeg_speed(speed_text or "")
        eta = None if done or speed is None else (total_seconds - out_seconds) / speed
        return (
            f"[{day}] {percent:5.1f}%  "
            f"{format_seconds(out_seconds)}/{format_seconds(total_seconds)}  "
            f"speed={speed_text or '?'}  ETA {format_seconds(eta)}"
        )
    return f"[{day}] {format_seconds(out_seconds)}  speed={speed_text or '?'}"


def run_ffmpeg(cmd: list[str], day: str, total_seconds: float | None, args: argparse.Namespace) -> int:
    if args.no_progress:
        return subprocess.run(cmd).returncode

    out_seconds = 0.0
    speed_text: str | None = None
    last_printed = 0.0
    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert process.stdout is not None
    for raw_line in process.stdout:
        line = raw_line.strip()
        if not line:
            continue

        if "=" not in line:
            log(f"[{day}] {line}", file=sys.stderr)
            continue

        key, value = line.split("=", 1)
        if key in {"out_time_us", "out_time_ms"}:
            try:
                out_seconds = max(out_seconds, int(value) / 1_000_000)
            except ValueError:
                pass
        elif key == "out_time":
            parsed = parse_ffmpeg_time(value)
            if parsed is not None:
                out_seconds = max(out_seconds, parsed)
        elif key == "speed":
            speed_text = value
        elif key == "progress":
            now = time.monotonic()
            done = value == "end"
            if done or now - last_printed >= args.progress_interval:
                log(progress_message(day, out_seconds, total_seconds, speed_text, done))
                last_printed = now

    return process.wait()


def merge_day(
    ffmpeg: str,
    ffprobe: str | None,
    day: str,
    clips: list[Path],
    output_dir: Path,
    args: argparse.Namespace,
) -> bool:
    output = output_dir / f"front_{day}.mp4"
    if output.exists() and not args.overwrite:
        log(f"已存在，跳过: {output}")
        return True

    duration = None if args.no_progress else total_duration(ffprobe, clips)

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
            "-nostdin",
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
        total_text = format_seconds(duration) if duration else "未知时长"
        log(f"开始合并 {day}: {len(clips)} 个片段，约 {total_text} -> {output}")
        returncode = run_ffmpeg(cmd, day, duration, args)
        if returncode != 0:
            log(f"合并失败: {day}", file=sys.stderr)
            temp_output.unlink(missing_ok=True)
            return False
        temp_output.replace(output)
        first_mtime = clips[0].stat().st_mtime
        os.utime(output, (first_mtime, first_mtime))
        log(f"完成 {day}: {output}")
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
        log(f"检查 {day}: {len(clips)} 个片段")
        clips = [clip for clip in clips if probe_ok(ffprobe, clip)]
    if args.decode_check:
        log(f"完整试读 {day}: {len(clips)} 个片段")
        clips = [clip for clip in clips if decode_ok(ffmpeg, clip)]
    if not clips:
        log(f"{day}: 没有可用片段，跳过")
        return True
    return merge_day(ffmpeg, ffprobe, day, clips, output_dir, args)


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
            log(f"没有找到这一天的片段: {missing_day}", file=sys.stderr)

    if not groups:
        log(f"没有找到可处理的视频: {input_dir}", file=sys.stderr)
        return 1

    if args.dry_run:
        for day, clips in groups.items():
            print(f"{day}: {len(clips)} 个")
            for clip in clips:
                when = dt.datetime.fromtimestamp(clip.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                print(f"  {when}  {clip.name}")
        return 0

    ffmpeg = require_tool("ffmpeg")
    ffprobe = None if args.skip_probe and args.no_progress else require_tool("ffprobe")
    output_dir.mkdir(parents=True, exist_ok=True)

    if args.jobs == 1 or len(groups) == 1:
        ok = True
        for day, clips in groups.items():
            ok = process_day(ffmpeg, ffprobe, day, clips, output_dir, args) and ok
    else:
        workers = min(args.jobs, len(groups))
        log(f"并行处理 {len(groups)} 天，jobs={workers}")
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
                    log(f"处理失败: {day} ({exc})", file=sys.stderr)
                    day_ok = False
                ok = day_ok and ok

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
