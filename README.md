# HP-F975X 行车记录仪 FRONT 视频合并工具

一个极简 Python 脚本，用来把 HP-F975X 系列行车记录仪 `FRONT` 目录里的短片段，按源文件的修改日期合并成每天一个更通用的 MP4 长视频。

适合这些文件：

- `HPIM0001.MOV` 这类普通前摄片段
- `EMER0001.MOV` 这类紧急录像片段
- 文件名编号不连续、混有普通/紧急录像、相机编号循环的情况

脚本默认按文件“修改时间”排序和分组，而不是只看文件名编号。这样更适合行车记录仪从存储卡复制出来后的真实时间线。

## 功能

- 按修改日期分组：每天输出一个 `front_YYYY-MM-DD.mp4`
- 按修改时间排序：同一天内从早到晚拼接
- 支持 `HPIM####` 和 `EMER####` 文件名
- 自动跳过明显坏掉或没有视频流的文件
- 输出 H.264/AAC MP4，普通播放器更容易打开
- 支持 Apple 硬件编码加速
- 支持按日期并行处理

## 准备

需要 Python 3 和 ffmpeg。

macOS 可以用 Homebrew 安装：

```bash
brew install ffmpeg
```

把行车记录仪存储卡里的 `FRONT` 文件夹放在本项目目录下，目录结构类似：

```text
hp-f975x/
  merge_dashcam_front.py
  FRONT/
    HPIM5002.MOV
    HPIM5003.MOV
    EMER0230.MOV
```

## 先预览

正式处理前，建议先看分组和排序是否正确：

```bash
python3 merge_dashcam_front.py --dry-run
```

如果某个文件的修改日期异常，比如显示成 `2020-01-01`，它会被分到那一天。这是脚本按“源文件修改日期日”工作的结果。

## 基本使用

默认模式会用硬件 H.264 编码，速度快，兼容性好，体积也会比原始片段小很多：

```bash
python3 merge_dashcam_front.py FRONT -o merged
```

输出文件会放到 `merged/`：

```text
merged/front_2026-08-15.mp4
merged/front_2026-08-16.mp4
```

脚本只读取 `FRONT/` 里的源文件，不会修改原始录像。

## 更快

按日期并行处理可以加快整批转换。建议先从 `2` 开始：

```bash
python3 merge_dashcam_front.py FRONT -o merged --jobs 2
```

如果电脑和磁盘都比较轻松，可以试：

```bash
python3 merge_dashcam_front.py FRONT -o merged --jobs 3
```

并行太高可能反而变慢，因为多个 ffmpeg 进程会同时抢磁盘读取和硬件编码器。

处理时脚本会默认每隔 5 秒打印一次进度：

```text
[2026-08-15]  37.2%  00:27:09/01:13:00  speed=3.1x  ETA 00:14:45
```

如果想更频繁一点：

```bash
python3 merge_dashcam_front.py FRONT -o merged --jobs 2 --progress-interval 2
```

如果想看 ffmpeg 原始输出：

```bash
python3 merge_dashcam_front.py FRONT -o merged --no-progress
```

## 转换模式

最快，只重新封装，视频不重新压缩，体积通常不会小很多：

```bash
python3 merge_dashcam_front.py FRONT -o merged --mode copy
```

推荐，硬件 H.264，速度快，兼容性好：

```bash
python3 merge_dashcam_front.py FRONT -o merged --mode fast --video-bitrate 5000k
```

更小，硬件 HEVC/H.265，老设备兼容性稍弱：

```bash
python3 merge_dashcam_front.py FRONT -o merged --mode hevc --video-bitrate 3500k
```

更慢，软件 H.264，适合想细调体积和画质：

```bash
python3 merge_dashcam_front.py FRONT -o merged --mode small --crf 26
```

`--crf` 越小越清晰，文件也越大。常用范围是 `23` 到 `30`。

## 只处理某一天

```bash
python3 merge_dashcam_front.py FRONT -o merged --date 2026-08-15
```

可以指定多天：

```bash
python3 merge_dashcam_front.py FRONT -o merged --date 2026-08-15 --date 2026-08-16
```

如果输出文件已经存在，默认会跳过。需要重做时加 `--overwrite`：

```bash
python3 merge_dashcam_front.py FRONT -o merged --date 2026-08-15 --overwrite
```

## 坏文件处理

默认会用 `ffprobe` 做快速检查，明显坏掉或没有视频流的文件会跳过。

如果遇到合并到一半失败，可以用完整解码检查，速度会慢一些：

```bash
python3 merge_dashcam_front.py FRONT -o merged --decode-check
```

## 常用参数

```text
--dry-run                 只预览分组和排序，不生成视频
--date YYYY-MM-DD         只处理指定日期，可重复
--jobs N                  并行处理 N 个日期
--progress-interval 5     进度打印间隔秒数
--no-progress             不解析进度，显示 ffmpeg 原始输出
--mode copy|fast|hevc|small
--video-bitrate 5000k     fast/hevc 模式视频码率
--audio-bitrate 32k       AAC 音频码率
--overwrite               覆盖已存在的输出文件
--all-videos              不限制 HPIM/EMER 文件名，读取所有视频扩展名
--decode-check            完整试读每个片段，坏片段会跳过
```

## 许可证

本项目使用 MIT License，见 [LICENSE](LICENSE)。
