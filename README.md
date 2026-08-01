# BiliCache2mp4

将 Bilibili 客户端离线缓存的视频文件转换为带封面的 MP4 格式。

## 原理

Bilibili 客户端的缓存以 DASH（Dynamic Adaptive Streaming over HTTP）分段形式存储：

- **视频流**和**音频流**分别存储为 `.m4s` 文件
- 每个 `.m4s` 文件前 9 字节是 Bilibili 添加的 ASCII `000000000` 头部
- 去除头部后即为标准 ISO BMFF (MP4) 文件

本脚本自动识别视频流和音频流，去除 Bilibili 自定义头部，使用 ffmpeg 将视频、音频和封面合并为完整的 MP4 文件（无需重新编码）。

## 环境要求

- **Python** >= 3.9
- **ffmpeg**（需在 PATH 中可用）

## 用法

```bash
# 基本用法
python bili_cache2mp4.py <缓存目录> [-o 输出目录]

# 示例
python bili_cache2mp4.py ~/Videos/bilibili
python bili_cache2mp4.py ~/Videos/bilibili -o ~/Videos/mp4_output

# 保留临时文件（调试用）
python bili_cache2mp4.py ./test -o ./output --no-cleanup
```

**参数说明：**

| 参数 | 说明 |
|------|------|
| `input_dir` | Bilibili 缓存根目录（包含多个以 cid 命名的子目录） |
| `-o, --output` | 输出目录，默认 `./output` |
| `--no-cleanup` | 保留转换过程中产生的临时文件 |

## 输入目录结构

缓存根目录下应包含若干以视频 `cid` 命名的子目录，每个子目录包含：

```
<缓存根目录>/
├── 10959719/                    # cid 目录
│   ├── videoInfo.json           # 视频元数据（标题、BV号等）
│   ├── .videoInfo               # 同上的隐藏文件版
│   ├── .playurl                 # DASH 流信息（用于识别视频/音频流）
│   ├── 10959719_da3-1-100024.m4s  # 视频流
│   ├── 10959719_da3-1-30280.m4s   # 音频流
│   ├── image.jpg                # 视频封面
│   └── ...
└── 9720812/
    └── ...
```

## 输出

转换后的 MP4 文件以视频标题命名（从 `videoInfo.json` 读取），包含：

- 原始视频流（不重新编码，保持画质）
- 原始音频流（不重新编码，保持音质）
- 内嵌封面图片

## License

MIT
