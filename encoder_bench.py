#!/usr/bin/env python3
"""HW/SW エンコーダーベンチマークツール.

動画ソースに対してソフトウェア/NVENCエンコーダーで品質値×プリセットの格子を
スイープし、SSIM・エンコード時間・ファイルサイズを測定して CSV に出力する。

設定は TOML ファイルで管理し、目標 SSIM と目標速度 (実時間比) の2軸で
最適設定を比較する表を生成する。
"""

from __future__ import annotations

import csv
import re
import shutil
import subprocess
import time
import tomllib
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Annotated

import typer

# ---------------------------------------------------------------------------
# データモデル
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CodecConfig:
    """エンコーダーのスイープ設定.

    Parameters
    ----------
    name : str
        ffmpeg に渡すコーデック名 (例: ``"libx264"``, ``"h264_nvenc"``)。
    quality_param : str
        品質パラメータの名称。``"crf"`` または ``"global_quality"``。
    quality_values : tuple[int, ...]
        テストする品質値の一覧。
    presets : tuple[str, ...]
        テストするプリセットの一覧
        (例: ``("medium", "slow")`` や ``("p1", "p4", "p7")``)。
    extra_args : tuple[str, ...]
        ffmpeg に追加で渡す引数 (例: ``("-rc", "constqp")``)。
    """

    name: str
    quality_param: str
    quality_values: tuple[int, ...]
    presets: tuple[str, ...]
    extra_args: tuple[str, ...] = ()


@dataclass
class EncodeResult:
    """1 回のエンコード測定結果.

    Parameters
    ----------
    source : str
        ソース動画のファイル名。
    codec : str
        使用したコーデック名。
    quality_param : str
        品質パラメータの名称。
    quality_value : int
        品質パラメータの値。
    preset : str
        使用したプリセット。
    ssim : float
        SSIM (All) の値。
    encode_time_sec : float
        エンコード所要時間 (秒)。
    speed_ratio : float
        実時間比 (ソース再生時間 / エンコード時間)。
        1.0 でリアルタイム、10.0 で 10 倍速。
    file_size_bytes : int
        出力ファイルのサイズ (バイト)。
    file_size_mb : float
        出力ファイルのサイズ (MiB)。
    bitrate_kbps : float
        出力ファイルのビットレート (kbps)。
    """

    source: str
    codec: str
    quality_param: str
    quality_value: int
    preset: str
    ssim: float
    encode_time_sec: float
    speed_ratio: float
    file_size_bytes: int
    file_size_mb: float
    bitrate_kbps: float


@dataclass(frozen=True)
class BenchConfig:
    """TOML 設定ファイルから構築されるベンチマーク設定.

    Parameters
    ----------
    codecs : list[CodecConfig]
        スイープ対象のコーデック設定リスト。
    target_ssims : list[float]
        目標 SSIM 値のリスト。
    target_speeds : list[float]
        目標実時間比のリスト。
    """

    codecs: list[CodecConfig]
    target_ssims: list[float]
    target_speeds: list[float]


# ---------------------------------------------------------------------------
# TOML パーサー
# ---------------------------------------------------------------------------


def load_config(path: Path) -> BenchConfig:
    """TOML 設定ファイルを読み込み BenchConfig を構築する.

    Parameters
    ----------
    path : Path
        TOML ファイルのパス。

    Returns
    -------
    BenchConfig
        パース済みのベンチマーク設定。

    Raises
    ------
    KeyError
        必須キーが設定ファイルに存在しない場合。
    ValueError
        設定値が不正な場合。
    """
    with open(path, "rb") as f:
        raw = tomllib.load(f)

    # targets セクション
    targets = raw.get("targets", {})
    target_ssims = [float(v) for v in targets.get("ssim", [])]
    target_speeds = [float(v) for v in targets.get("speed", [])]

    for v in target_ssims:
        if not 0.0 <= v <= 1.0:
            raise ValueError(f"target ssim must be 0.0-1.0, got {v}")
    for v in target_speeds:
        if v <= 0.0:
            raise ValueError(f"target speed must be > 0.0, got {v}")

    # codecs セクション
    codecs_raw = raw.get("codecs", {})
    if not codecs_raw:
        raise KeyError("No [codecs.*] sections found in config")

    codecs: list[CodecConfig] = []
    for name, cfg in codecs_raw.items():
        codec = CodecConfig(
            name=name,
            quality_param=cfg["quality_param"],
            quality_values=tuple(int(v) for v in cfg["quality_values"]),
            presets=tuple(str(v) for v in cfg["presets"]),
            extra_args=tuple(str(v) for v in cfg.get("extra_args", [])),
        )
        codecs.append(codec)

    return BenchConfig(
        codecs=codecs,
        target_ssims=target_ssims,
        target_speeds=target_speeds,
    )


# ---------------------------------------------------------------------------
# ffmpeg ユーティリティ
# ---------------------------------------------------------------------------


def get_video_duration(source: Path) -> float:
    """ffprobe でソース動画の再生時間 (秒) を取得する.

    Parameters
    ----------
    source : Path
        動画ファイルのパス。

    Returns
    -------
    float
        再生時間 (秒)。

    Raises
    ------
    RuntimeError
        ffprobe の実行に失敗した場合。
    """
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(source),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(
            f"ffprobe failed for {source}: {result.stderr.strip()}"
        )
    return float(result.stdout.strip())


def run_encode(
    source: Path,
    output: Path,
    codec: CodecConfig,
    preset: str,
    quality_value: int,
) -> float:
    """ffmpeg でエンコードを実行し、所要時間を返す.

    Parameters
    ----------
    source : Path
        ソース動画のパス。
    output : Path
        出力先ファイルパス。
    codec : CodecConfig
        使用するコーデック設定。
    preset : str
        使用するプリセット。
    quality_value : int
        品質パラメータの値。

    Returns
    -------
    float
        エンコード所要時間 (秒)。

    Raises
    ------
    RuntimeError
        ffmpeg の実行に失敗した場合。
    """
    cmd: list[str] = [
        "ffmpeg",
        "-y",
        "-i", str(source),
        "-an",
        "-c:v", codec.name,
        "-preset", preset,
    ]
    cmd.extend(codec.extra_args)
    cmd.extend([f"-{codec.quality_param}", str(quality_value)])
    cmd.append(str(output))

    start = time.perf_counter()
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    elapsed = time.perf_counter() - start

    if result.returncode != 0:
        raise RuntimeError(
            f"ffmpeg encode failed ({codec.name} preset={preset} "
            f"q={quality_value}):\n{result.stderr[-500:]}"
        )
    return elapsed


def measure_ssim(source: Path, encoded: Path) -> float:
    """ffmpeg の ssim フィルタでフレーム平均 SSIM (All) を測定する.

    Parameters
    ----------
    source : Path
        オリジナル動画のパス。
    encoded : Path
        エンコード済み動画のパス。

    Returns
    -------
    float
        SSIM All の値。

    Raises
    ------
    RuntimeError
        ffmpeg の実行または SSIM 値の抽出に失敗した場合。
    """
    cmd = [
        "ffmpeg",
        "-i", str(encoded),
        "-i", str(source),
        "-lavfi", "ssim",
        "-f", "null",
        "-",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    # ssim フィルタの出力は stderr に書かれる
    match = re.search(r"All:(\d+\.\d+)", result.stderr)
    if match is None:
        raise RuntimeError(
            f"Failed to parse SSIM from ffmpeg output:\n"
            f"{result.stderr[-500:]}"
        )
    return float(match.group(1))


# ---------------------------------------------------------------------------
# 測定
# ---------------------------------------------------------------------------


def run_single_benchmark(
    source: Path,
    codec: CodecConfig,
    preset: str,
    quality_value: int,
    encoded_dir: Path,
    duration_sec: float,
) -> EncodeResult:
    """単一のエンコード設定でベンチマークを実行する.

    Parameters
    ----------
    source : Path
        ソース動画のパス。
    codec : CodecConfig
        使用するコーデック設定。
    preset : str
        使用するプリセット。
    quality_value : int
        品質パラメータの値。
    encoded_dir : Path
        エンコード済みファイルの出力先ディレクトリ。
    duration_sec : float
        ソース動画の再生時間 (秒)。

    Returns
    -------
    EncodeResult
        測定結果。
    """
    stem = source.stem
    output_name = (
        f"{stem}_{codec.name}_{preset}_{codec.quality_param}{quality_value}.mp4"
    )
    output = encoded_dir / output_name

    print(
        f"  [{codec.name}] preset={preset} "
        f"{codec.quality_param}={quality_value} ... ",
        end="",
        flush=True,
    )
    encode_time = run_encode(source, output, codec, preset, quality_value)
    ssim_value = measure_ssim(source, output)
    file_size = output.stat().st_size
    file_size_mb = round(file_size / (1024 * 1024), 2)
    bitrate_kbps = (
        round((file_size * 8) / (duration_sec * 1000), 1)
        if duration_sec > 0
        else 0.0
    )
    speed_ratio = (
        round(duration_sec / encode_time, 2)
        if encode_time > 0
        else 0.0
    )

    print(
        f"SSIM={ssim_value:.6f}  "
        f"time={encode_time:.1f}s  "
        f"speed={speed_ratio:.2f}x  "
        f"size={file_size_mb:.1f}MiB"
    )

    return EncodeResult(
        source=source.name,
        codec=codec.name,
        quality_param=codec.quality_param,
        quality_value=quality_value,
        preset=preset,
        ssim=ssim_value,
        encode_time_sec=round(encode_time, 2),
        speed_ratio=speed_ratio,
        file_size_bytes=file_size,
        file_size_mb=file_size_mb,
        bitrate_kbps=bitrate_kbps,
    )


def run_codec_benchmarks(
    source: Path,
    codec: CodecConfig,
    encoded_dir: Path,
    duration_sec: float,
) -> list[EncodeResult]:
    """1 つのコーデックについて全プリセット×全品質値のベンチマークを実行する.

    Parameters
    ----------
    source : Path
        ソース動画のパス。
    codec : CodecConfig
        使用するコーデック設定。
    encoded_dir : Path
        エンコード済みファイルの出力先ディレクトリ。
    duration_sec : float
        ソース動画の再生時間 (秒)。

    Returns
    -------
    list[EncodeResult]
        全プリセット×全品質値の測定結果リスト。
    """
    results: list[EncodeResult] = []
    for preset in codec.presets:
        for qv in codec.quality_values:
            try:
                result = run_single_benchmark(
                    source, codec, preset, qv, encoded_dir, duration_sec
                )
                results.append(result)
            except RuntimeError as e:
                print(f"ERROR: {e}")
    return results


# ---------------------------------------------------------------------------
# CSV 出力
# ---------------------------------------------------------------------------

ENCODE_RESULT_FIELDS = [f.name for f in fields(EncodeResult)]

COMPARISON_FIELDS = [
    "target_ssim",
    "target_speed",
    "codec",
    "preset",
    "quality_param",
    "quality_value",
    "ssim",
    "speed_ratio",
    "encode_time_sec",
    "file_size_bytes",
    "file_size_mb",
    "bitrate_kbps",
]


def write_codec_csv(results: list[EncodeResult], path: Path) -> None:
    """コーデック別の測定結果を CSV に書き出す.

    Parameters
    ----------
    results : list[EncodeResult]
        書き出す測定結果のリスト。
    path : Path
        出力先 CSV ファイルパス。
    """
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=ENCODE_RESULT_FIELDS)
        writer.writeheader()
        for r in results:
            writer.writerow(asdict(r))


def build_comparison_rows(
    all_results: list[EncodeResult],
    target_ssims: list[float],
    target_speeds: list[float],
) -> list[dict[str, object]]:
    """目標 SSIM × 目標速度の比較テーブルの行を構築する.

    各 (target_ssim, target_speed) の組み合わせについて、全コーデック・全設定の
    中から以下の条件を満たす設定を選択する:

    - SSIM >= target_ssim
    - speed_ratio >= target_speed

    上記を満たす候補のうち、file_size_bytes が最小のものを最適設定とする。
    該当なしの場合は codec 以降を空文字にする。

    Parameters
    ----------
    all_results : list[EncodeResult]
        全コーデック・全プリセット・全品質値の測定結果。
    target_ssims : list[float]
        目標 SSIM 値のリスト。
    target_speeds : list[float]
        目標実時間比のリスト。

    Returns
    -------
    list[dict[str, object]]
        CSV 書き出し用の辞書リスト。
    """
    empty_row: dict[str, object] = {
        k: "" for k in COMPARISON_FIELDS
        if k not in ("target_ssim", "target_speed")
    }

    rows: list[dict[str, object]] = []
    for target_ssim in sorted(target_ssims, reverse=True):
        for target_speed in sorted(target_speeds):
            candidates = [
                r for r in all_results
                if r.ssim >= target_ssim and r.speed_ratio >= target_speed
            ]
            row: dict[str, object] = {
                "target_ssim": target_ssim,
                "target_speed": target_speed,
            }
            if candidates:
                best = min(candidates, key=lambda r: r.file_size_bytes)
                row["codec"] = best.codec
                row["preset"] = best.preset
                row["quality_param"] = best.quality_param
                row["quality_value"] = best.quality_value
                row["ssim"] = best.ssim
                row["speed_ratio"] = best.speed_ratio
                row["encode_time_sec"] = best.encode_time_sec
                row["file_size_bytes"] = best.file_size_bytes
                row["file_size_mb"] = best.file_size_mb
                row["bitrate_kbps"] = best.bitrate_kbps
            else:
                row.update(empty_row)
            rows.append(row)
    return rows


def write_comparison_csv(rows: list[dict[str, object]], path: Path) -> None:
    """比較表を CSV に書き出す.

    Parameters
    ----------
    rows : list[dict[str, object]]
        ``build_comparison_rows`` の戻り値。
    path : Path
        出力先 CSV ファイルパス。
    """
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COMPARISON_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


# ---------------------------------------------------------------------------
# メイン処理
# ---------------------------------------------------------------------------


def process_source(
    source: Path,
    config: BenchConfig,
    output_dir: Path,
    cleanup: bool,
) -> None:
    """1 つのソース動画に対して全ベンチマークを実行し CSV を書き出す.

    全コーデックのスイープ完了後にまとめて CSV を出力する。

    Parameters
    ----------
    source : Path
        ソース動画のパス。
    config : BenchConfig
        ベンチマーク設定。
    output_dir : Path
        結果出力先の親ディレクトリ。
    cleanup : bool
        True の場合、全測定完了後にエンコード済み動画を削除する。
    """
    print(f"\n{'='*60}")
    print(f"Source: {source}")
    print(f"{'='*60}")

    duration_sec = get_video_duration(source)
    print(f"Duration: {duration_sec:.1f}s")

    stem = source.stem
    source_dir = output_dir / stem
    encoded_dir = source_dir / "encoded"
    encoded_dir.mkdir(parents=True, exist_ok=True)

    all_results: list[EncodeResult] = []
    codec_results: dict[str, list[EncodeResult]] = {}

    # 全コーデックのスイープ
    for codec in config.codecs:
        total_jobs = len(codec.presets) * len(codec.quality_values)
        print(f"\n--- {codec.name} ({total_jobs} jobs) ---")
        results = run_codec_benchmarks(
            source, codec, encoded_dir, duration_sec
        )
        all_results.extend(results)
        if results:
            codec_results[codec.name] = results

    # CSV 一括出力
    print("\n--- Writing CSVs ---")
    for codec_name, results in codec_results.items():
        csv_path = source_dir / f"{stem}_{codec_name}.csv"
        write_codec_csv(results, csv_path)
        print(f"  -> {csv_path}")

    if all_results and config.target_ssims and config.target_speeds:
        rows = build_comparison_rows(
            all_results, config.target_ssims, config.target_speeds
        )
        comparison_path = source_dir / f"{stem}_comparison.csv"
        write_comparison_csv(rows, comparison_path)
        print(f"  -> {comparison_path}")

    # クリーンアップ
    if cleanup and encoded_dir.exists():
        shutil.rmtree(encoded_dir)
        print(f"Cleaned up: {encoded_dir}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

app = typer.Typer(
    help="HW/SW エンコーダーベンチマークツール",
    add_completion=False,
)


@app.command()
def run(
    sources: Annotated[
        list[Path],
        typer.Argument(help="ソース動画ファイル (複数指定可)"),
    ],
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="TOML 設定ファイルパス"),
    ],
    output_dir: Annotated[
        Path,
        typer.Option("--output-dir", "-o", help="結果出力先ディレクトリ"),
    ] = Path("./results"),
    cleanup: Annotated[
        bool,
        typer.Option("--cleanup", help="測定後にエンコード済み動画を削除"),
    ] = False,
) -> None:
    """動画エンコーダーのベンチマークを実行する."""
    # 外部ツールの存在確認
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            typer.echo(f"Error: {tool} not found in PATH.", err=True)
            raise typer.Exit(code=1)

    # ソースファイルの存在確認
    for s in sources:
        if not s.is_file():
            typer.echo(f"Error: File not found: {s}", err=True)
            raise typer.Exit(code=1)

    # 設定ファイルの読み込み
    if not config.is_file():
        typer.echo(f"Error: Config file not found: {config}", err=True)
        raise typer.Exit(code=1)

    try:
        bench_config = load_config(config)
    except (KeyError, ValueError, tomllib.TOMLDecodeError) as e:
        typer.echo(f"Error: Invalid config file: {e}", err=True)
        raise typer.Exit(code=1)

    output_dir.mkdir(parents=True, exist_ok=True)

    # スイープ内容の要約表示
    total_jobs = sum(
        len(c.presets) * len(c.quality_values) for c in bench_config.codecs
    )
    print(f"Output directory: {output_dir.resolve()}")
    print(f"Config: {config}")
    print(f"Target SSIMs: {bench_config.target_ssims}")
    print(f"Target speeds: {bench_config.target_speeds}")
    print(f"Codecs: {[c.name for c in bench_config.codecs]}")
    print(f"Total jobs per source: {total_jobs}")
    print(f"Cleanup: {cleanup}")

    for source in sources:
        process_source(source, bench_config, output_dir, cleanup)

    print(f"\n{'='*60}")
    print("All benchmarks completed.")


if __name__ == "__main__":
    app()
