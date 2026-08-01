#!/usr/bin/env python3
"""
BiliCache2mp4 - 将 Bilibili 离线缓存的视频文件转换为 MP4 格式。

Bilibili 客户端的缓存文件以 DASH 分段形式存储，每个 .m4s 文件头部有 9 字节的
"000000000" 前缀。去除前缀后即为标准 MP4 文件，可用 ffmpeg 直接处理。

用法:
    python bili_cache2mp4.py <缓存目录> [-o 输出目录] [--no-cleanup]
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Bilibili 在 .m4s 文件头部添加的 9 字节前缀
BILIBILI_HEADER = b"000000000"
BILIBILI_HEADER_LEN = len(BILIBILI_HEADER)


def find_cache_dirs(input_dir: Path) -> list[Path]:
    """扫描输入目录，找到所有包含 videoInfo.json 或 .videoInfo 的缓存子目录。"""
    cache_dirs = []
    if not input_dir.is_dir():
        print(f"错误: 输入目录不存在: {input_dir}", file=sys.stderr)
        sys.exit(1)

    for entry in sorted(input_dir.iterdir()):
        if not entry.is_dir():
            continue
        # 检查是否包含视频信息文件
        if (entry / "videoInfo.json").exists() or (entry / ".videoInfo").exists():
            cache_dirs.append(entry)

    if not cache_dirs:
        print(f"警告: 在 {input_dir} 中未找到任何 Bilibili 缓存目录", file=sys.stderr)

    return cache_dirs


def read_video_info(cache_dir: Path) -> dict:
    """从 videoInfo.json 或 .videoInfo 读取视频元数据。"""
    for name in ("videoInfo.json", ".videoInfo"):
        info_path = cache_dir / name
        if info_path.exists():
            try:
                with open(info_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (json.JSONDecodeError, IOError) as e:
                print(f"警告: 无法解析 {info_path}: {e}", file=sys.stderr)
    return {}


def get_output_title(video_info: dict) -> str:
    """从 videoInfo 中提取视频标题，作为输出文件名的基础。"""
    title = video_info.get("title", "").strip()
    if not title:
        # 如果 title 不存在，尝试用 tabName
        title = video_info.get("tabName", "").strip()
    if not title:
        # 最后回退到 cid
        title = str(video_info.get("cid", "unknown"))
    return title


def sanitize_filename(filename: str) -> str:
    """将文件名中的非法字符替换为下划线。"""
    # Windows 和 Linux 均不支持的文件名字符
    illegal_chars = r'[\\/:*?"<>|]'
    sanitized = re.sub(illegal_chars, "_", filename)
    # 去除首尾空格和点
    sanitized = sanitized.strip(". ")
    if not sanitized:
        sanitized = "unknown"
    return sanitized


def resolve_filename_conflict(output_dir: Path, base_name: str, video_info: dict) -> str:
    """解决文件名冲突：如已存在同名文件，追加 _p{N} 后缀。"""
    candidate = base_name + ".mp4"
    if not (output_dir / candidate).exists():
        return candidate

    # 尝试用分P号区分
    p = video_info.get("p")
    if p is not None:
        candidate = f"{base_name}_p{p}.mp4"
        if not (output_dir / candidate).exists():
            return candidate

    # 最终回退：加数字后缀
    counter = 1
    while True:
        candidate = f"{base_name}_{counter}.mp4"
        if not (output_dir / candidate).exists():
            return candidate
        counter += 1


def identify_streams(cache_dir: Path) -> tuple[Path | None, Path | None]:
    """识别缓存目录中的视频流和音频流 .m4s 文件。

    优先通过 .playurl 中的 DASH 信息匹配，回退到 ffprobe 检测。
    返回 (video_path, audio_path)。
    """
    m4s_files = sorted(cache_dir.glob("*.m4s"))
    if not m4s_files:
        return None, None

    # 方案1: 通过 .playurl 识别
    playurl_path = cache_dir / ".playurl"
    if playurl_path.exists():
        result = _identify_via_playurl(m4s_files, playurl_path)
        if result[0] is not None or result[1] is not None:
            return result

    # 方案2: 通过 ffprobe 检测
    return _identify_via_ffprobe(m4s_files)


def _extract_media_id_from_url(url: str) -> str | None:
    """从 DASH baseUrl 中提取 media_id。

    URL 中包含文件名，格式为: {cid}_da{N}-1-{media_id}.m4s
    例如: .../10959719_da3-1-100024.m4s?...
    """
    match = re.search(r"(\d+)_da\d+-1-(\d+)\.m4s", url)
    if match:
        return match.group(2)
    return None


def _identify_via_playurl(m4s_files: list[Path], playurl_path: Path) -> tuple[Path | None, Path | None]:
    """通过 .playurl 文件中的 DASH 信息匹配视频/音频文件。

    从 baseUrl 的文件名中提取实际的 media_id（不是 id 字段，id 字段是画质编号），
    再与本地 .m4s 文件名精确匹配。
    """
    try:
        with open(playurl_path, "r", encoding="utf-8") as f:
            playurl = json.load(f)
    except (json.JSONDecodeError, IOError):
        return None, None

    dash = playurl.get("data", {}).get("dash", {})
    if not dash:
        return None, None

    # 从 baseUrl 的文件名中提取 media_id
    video_media_id = None
    audio_media_id = None

    video_list = dash.get("video", [])
    if video_list:
        base_url = video_list[0].get("baseUrl") or video_list[0].get("base_url", "")
        video_media_id = _extract_media_id_from_url(base_url)

    audio_list = dash.get("audio", [])
    if audio_list:
        base_url = audio_list[0].get("baseUrl") or audio_list[0].get("base_url", "")
        audio_media_id = _extract_media_id_from_url(base_url)

    if video_media_id is None and audio_media_id is None:
        return None, None

    # 精确匹配: 文件名中的 media_id 必须完全一致
    # 文件名格式: {cid}_da{N}-1-{media_id}.m4s
    video_path = None
    audio_path = None
    for f in m4s_files:
        name = f.name
        m = re.search(r"_da\d+-1-(\d+)\.m4s$", name)
        if not m:
            continue
        file_media_id = m.group(1)
        if video_media_id is not None and file_media_id == video_media_id:
            video_path = f
        elif audio_media_id is not None and file_media_id == audio_media_id:
            audio_path = f

    return video_path, audio_path


def _identify_via_ffprobe(m4s_files: list[Path]) -> tuple[Path | None, Path | None]:
    """通过 ffprobe 检测每段流是视频还是音频。

    先将 .m4s 头部去除后写入临时文件，再调用 ffprobe 判断。
    """
    video_path = None
    audio_path = None

    for f in m4s_files:
        codec_type = _probe_codec_type(f)
        if codec_type == "video" and video_path is None:
            video_path = f
        elif codec_type == "audio" and audio_path is None:
            audio_path = f

    return video_path, audio_path


def _probe_codec_type(m4s_path: Path) -> str | None:
    """去除头部后探测 .m4s 文件的编码类型（video/audio）。"""
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
        tmp_path = Path(tmp.name)
        try:
            _strip_header_to_file(m4s_path, tmp_path)
            result = subprocess.run(
                [
                    "ffprobe", "-v", "quiet",
                    "-select_streams", "v:0",
                    "-show_entries", "stream=codec_type",
                    "-of", "csv=p=0",
                    str(tmp_path),
                ],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            codec_type = result.stdout.strip()
            if codec_type:
                return codec_type

            # 再检查音频流
            result = subprocess.run(
                [
                    "ffprobe", "-v", "quiet",
                    "-select_streams", "a:0",
                    "-show_entries", "stream=codec_type",
                    "-of", "csv=p=0",
                    str(tmp_path),
                ],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            codec_type = result.stdout.strip()
            return codec_type if codec_type else None
        finally:
            tmp_path.unlink(missing_ok=True)


def _strip_header_to_file(src: Path, dst: Path) -> None:
    """去除 Bilibili 的 9 字节头部，将原始 MP4 数据写入目标文件。"""
    with open(src, "rb") as f_in:
        header = f_in.read(BILIBILI_HEADER_LEN)
        if header != BILIBILI_HEADER:
            # 如果不是以预期头部开头，则从头开始写入（可能是变体格式）
            f_in.seek(0)
        with open(dst, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)


def convert_video(
    cache_dir: Path,
    output_dir: Path,
    *,
    cleanup: bool = True,
) -> bool:
    """转换单个缓存目录下的视频。

    返回 True 表示转换成功，False 表示失败。
    """
    cid = cache_dir.name
    print(f"\n{'='*60}")
    print(f"处理: {cache_dir}")

    # 1. 读取元数据
    video_info = read_video_info(cache_dir)
    if not video_info:
        print(f"  跳过: 无法读取 videoInfo", file=sys.stderr)
        return False

    title = get_output_title(video_info)
    safe_title = sanitize_filename(title)
    print(f"  标题: {title}")

    # 2. 识别视频/音频流
    video_file, audio_file = identify_streams(cache_dir)
    if video_file is None:
        print(f"  跳过: 未找到视频流 (.m4s)", file=sys.stderr)
        return False
    if audio_file is None:
        print(f"  跳过: 未找到音频流 (.m4s)", file=sys.stderr)
        return False

    print(f"  视频流: {video_file.name}")
    print(f"  音频流: {audio_file.name}")

    # 3. 封面图片
    cover_path = cache_dir / "image.jpg"
    if cover_path.exists():
        print(f"  封面: image.jpg")
    else:
        print(f"  封面: 未找到")
        cover_path = None

    # 4. 去除头部，写入临时文件
    output_dir.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="bili_cache_"))
    video_tmp = temp_dir / f"{video_file.stem}.mp4"
    audio_tmp = temp_dir / f"{audio_file.stem}.mp4"

    try:
        print(f"  去除 9 字节头部...")
        _strip_header_to_file(video_file, video_tmp)
        _strip_header_to_file(audio_file, audio_tmp)

        # 5. 用 ffmpeg 合并
        output_name = resolve_filename_conflict(output_dir, safe_title, video_info)
        output_path = output_dir / output_name

        print(f"  合并中 -> {output_path}")
        success = _ffmpeg_merge(video_tmp, audio_tmp, cover_path, output_path, title)

        if success:
            print(f"  ✓ 完成: {output_path}")
            return True
        else:
            print(f"  ✗ 转换失败", file=sys.stderr)
            return False
    finally:
        if cleanup:
            shutil.rmtree(temp_dir, ignore_errors=True)
            print(f"  临时文件已清理")
        else:
            print(f"  临时文件保留在: {temp_dir}")


def _ffmpeg_merge(
    video_path: Path,
    audio_path: Path,
    cover_path: Path | None,
    output_path: Path,
    title: str,
) -> bool:
    """使用 ffmpeg 合并视频流、音频流和封面。"""
    cmd = [
        "ffmpeg", "-y",
        "-i", str(video_path),
        "-i", str(audio_path),
    ]

    if cover_path is not None and cover_path.exists():
        cmd.extend(["-i", str(cover_path)])

    # 映射流
    cmd.extend(["-map", "0:v:0"])   # 第一个输入的视频流
    cmd.extend(["-map", "1:a:0"])   # 第二个输入的音频流

    if cover_path is not None and cover_path.exists():
        cmd.extend(["-map", "2:v:0"])                    # 第三个输入的封面图片
        cmd.extend(["-disposition:v:1", "attached_pic"])  # 设为封面（attached picture）

    cmd.extend([
        "-c", "copy",                    # 视频和音频直接复制，不重新编码
        "-metadata", f"title={title}",
    ])

    # 如果有封面，封面流需要编码为 mjpeg
    if cover_path is not None and cover_path.exists():
        cmd.extend(["-c:v:1", "mjpeg"])

    cmd.append(str(output_path))

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if result.returncode != 0:
            # 打印 ffmpeg 错误信息以便调试
            stderr_lines = result.stderr.strip().split("\n")
            # 只显示最后几行（通常包含关键错误）
            for line in stderr_lines[-5:]:
                print(f"  [ffmpeg] {line}", file=sys.stderr)
            return False
        return True
    except FileNotFoundError:
        print("  错误: 未找到 ffmpeg，请确认 ffmpeg 已安装并在 PATH 中", file=sys.stderr)
        return False
    except Exception as e:
        print(f"  错误: ffmpeg 执行失败: {e}", file=sys.stderr)
        return False


def main():
    parser = argparse.ArgumentParser(
        description="将 Bilibili 离线缓存视频转换为 MP4 格式",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
    python bili_cache2mp4.py ~/Videos/bilibili
    python bili_cache2mp4.py ~/Videos/bilibili -o ~/Videos/mp4_output
    python bili_cache2mp4.py ./test -o ./output --no-cleanup
        """,
    )
    parser.add_argument(
        "input_dir",
        help="Bilibili 缓存根目录（包含多个 cid 子目录）",
    )
    parser.add_argument(
        "-o", "--output",
        default="./output",
        dest="output_dir",
        help="输出目录 (默认: ./output)",
    )
    parser.add_argument(
        "--no-cleanup",
        action="store_true",
        help="保留转换过程中产生的临时文件（调试用）",
    )
    args = parser.parse_args()

    input_dir = Path(args.input_dir)
    output_dir = Path(args.output_dir)

    # 扫描缓存目录
    cache_dirs = find_cache_dirs(input_dir)
    if not cache_dirs:
        print("没有找到任何缓存视频，退出。")
        sys.exit(0)

    print(f"找到 {len(cache_dirs)} 个缓存视频目录")
    print(f"输出目录: {output_dir}")

    # 逐个转换
    success_count = 0
    fail_count = 0
    for cache_dir in cache_dirs:
        if convert_video(cache_dir, output_dir, cleanup=not args.no_cleanup):
            success_count += 1
        else:
            fail_count += 1

    # 汇总
    print(f"\n{'='*60}")
    print(f"转换完成: 成功 {success_count} 个, 失败 {fail_count} 个")


if __name__ == "__main__":
    main()
