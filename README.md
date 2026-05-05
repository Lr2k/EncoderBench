# encoder_bench

動画エンコーダーのベンチマークツール。コーデック × プリセット × 品質値の格子をスイープし、SSIM・速度・ファイルサイズを測定する。

## 前提条件

- Python 3.11+（`tomllib` が標準ライブラリに必要）
- ffmpeg / ffprobe がPATHに存在すること
- `pip install typer`

Fedora デフォルトの ffmpeg には libx264 / libx265 が含まれない。必要なら RPM Fusion 版に入れ替える:

```bash
sudo dnf install \
  https://mirrors.rpmfusion.org/free/fedora/rpmfusion-free-release-$(rpm -E %fedora).noarch.rpm \
  https://mirrors.rpmfusion.org/nonfree/fedora/rpmfusion-nonfree-release-$(rpm -E %fedora).noarch.rpm
sudo dnf swap ffmpeg-free ffmpeg --allowerasing
```

## 使い方

```bash
python encoder_bench.py source.mp4 --config bench_config.toml
python encoder_bench.py source.mp4 --config bench_config.toml --output-dir ./results --cleanup
python encoder_bench.py a.mp4 b.mp4 -c bench_config.toml -o ./out
```

| オプション | 説明 |
|---|---|
| `SOURCE...` | ソース動画（複数可） |
| `--config`, `-c` | TOML 設定ファイル（必須） |
| `--output-dir`, `-o` | 出力先（デフォルト: `./results`） |
| `--cleanup` | 測定後にエンコード済み動画を削除 |

## 設定ファイル (TOML)

```toml
[targets]
ssim = [0.99, 0.98, 0.97]       # 目標 SSIM（0.0〜1.0）
speed = [0.5, 1.0, 5.0, 20.0]   # 目標速度（実時間比、1.0 = リアルタイム）

[codecs.libx264]
quality_param = "crf"                        # 品質パラメータ名
quality_values = [18, 22, 26, 30, 34]        # テストする値
presets = ["fast", "medium", "slow"]         # テストするプリセット

[codecs.h264_nvenc]
quality_param = "global_quality"
quality_values = [18, 22, 26, 30, 34]
presets = ["p1", "p4", "p7"]
extra_args = ["-rc", "constqp"]              # ffmpeg に追加する引数（省略可）
```

### 各コーデックのプリセット値

| コーデック | プリセット |
|---|---|
| libx264 / libx265 | ultrafast, superfast, veryfast, faster, fast, medium, slow, slower, veryslow |
| libsvtav1 | 0（最遅）〜 13（最速）、文字列で指定: `"0"`, `"4"`, `"8"` |
| h264_nvenc / hevc_nvenc / av1_nvenc | p1（最速）〜 p7（最遅） |

### コーデックの追加・削除

`[codecs.xxx]` セクションを追加・削除するだけでよい。`xxx` が ffmpeg の `-c:v` に渡される。利用不可能なコーデックはエラーをスキップして続行する。

## 出力

```
results/
  source/
    source_libx264.csv       # コーデック別の全測定結果
    source_libx265.csv
    source_comparison.csv    # 比較表
    encoded/                 # エンコード済み動画（--cleanup で削除）
```

### コーデック別 CSV

1行 = 1設定（コーデック × プリセット × 品質値）の測定結果。

| 列 | 説明 |
|---|---|
| source | ソースファイル名 |
| codec | コーデック名 |
| quality_param | crf / global_quality |
| quality_value | 品質値 |
| preset | プリセット |
| ssim | SSIM (All) |
| encode_time_sec | エンコード時間（秒） |
| speed_ratio | 実時間比（ソース再生時間 / エンコード時間） |
| file_size_bytes | ファイルサイズ（バイト） |
| file_size_mb | ファイルサイズ（MiB） |
| bitrate_kbps | ビットレート（kbps） |

### 比較表 CSV (`_comparison.csv`)

目標 SSIM × 目標速度の各組み合わせについて、全コーデック・全設定の中から **SSIM ≥ 目標 かつ speed ≥ 目標 を満たす最小ファイルサイズの設定** を1行に出力する。該当なしの場合は空欄になる。
