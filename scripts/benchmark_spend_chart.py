"""Fast local benchmark for spend chart memory usage."""

from __future__ import annotations

import argparse
import gc
import json
import logging
import subprocess
import resource
import tempfile
import time
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts import generate_spend_charts  # noqa: E402

logger = logging.getLogger(__name__)

DEFAULT_INPUT = PROJECT_ROOT / "data" / "transactions.csv"
DEFAULT_CACHE_INPUT = PROJECT_ROOT / "data" / "benchmark_transactions.csv"
DEFAULT_WINDOW = 31
DEFAULT_TOP_N_CATEGORIES = generate_spend_charts.DEFAULT_TOP_N_CATEGORIES


def _ru_maxrss_to_mb(ru_maxrss: int) -> float:
    rss_bytes = ru_maxrss if sys.platform == "darwin" else ru_maxrss * 1024
    return rss_bytes / (1024 * 1024)


def _peak_rss_mb() -> float:
    return _ru_maxrss_to_mb(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


@dataclass(frozen=True)
class BenchmarkResult:
    input_path: Path
    output_path: Path
    rows: int
    categories: int
    elapsed_seconds: float
    peak_rss_mb: float
    output_bytes: int
    include_heatmap: bool
    include_total_spend: bool
    include_category_share: bool
    include_customdata: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "input_path": str(self.input_path),
            "output_path": str(self.output_path),
            "rows": self.rows,
            "categories": self.categories,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "peak_rss_mb": round(self.peak_rss_mb, 2),
            "output_bytes": self.output_bytes,
            "include_heatmap": self.include_heatmap,
            "include_total_spend": self.include_total_spend,
            "include_category_share": self.include_category_share,
            "include_customdata": self.include_customdata,
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Benchmark spend chart memory and runtime locally."
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=DEFAULT_INPUT,
        help="CSV file containing real transactions to benchmark against.",
    )
    parser.add_argument(
        "--cache-input",
        type=Path,
        default=DEFAULT_CACHE_INPUT,
        help=(
            "Local cache path for a full Sheets export. "
            "Defaults to data/benchmark_transactions.csv."
        ),
    )
    parser.add_argument(
        "--refresh-from-sheets",
        action="store_true",
        help="Fetch the full transaction list from Sheets and refresh the cache.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional HTML path. Defaults to a temporary file.",
    )
    parser.add_argument("--window", type=int, default=DEFAULT_WINDOW)
    parser.add_argument(
        "--top-n-categories",
        type=int,
        default=DEFAULT_TOP_N_CATEGORIES,
    )
    parser.add_argument(
        "--skip-cleanup",
        action="store_true",
        help="Skip the cleanup pass to isolate chart costs.",
    )
    parser.add_argument(
        "--include-heatmap",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include the monthly heatmap in the benchmark chart.",
    )
    parser.add_argument(
        "--include-total-spend",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include the total rolling spend chart in the benchmark chart.",
    )
    parser.add_argument(
        "--include-category-share",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include the category share chart in the benchmark chart.",
    )
    parser.add_argument(
        "--include-customdata",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include heavier hover payloads in the benchmark chart.",
    )
    parser.add_argument(
        "--sweep-compact-matrix",
        action="store_true",
        help=(
            "Run the 8-way (2x2x2) matrix of include-total-spend, "
            "include-category-share, and include-customdata with heatmap disabled."
        ),
    )
    return parser


def _refresh_cache_from_sheets(cache_path: Path) -> Path:
    txns = generate_spend_charts.load_transactions_from_sheets()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    txns.to_csv(cache_path, index=False)
    return cache_path


def _resolve_input_path(input_path: Path, cache_path: Path) -> Path:
    if input_path != DEFAULT_INPUT:
        return input_path
    if cache_path.exists():
        return cache_path
    return input_path


def run_benchmark(
    *,
    input_path: Path,
    output_path: Optional[Path] = None,
    window: int = DEFAULT_WINDOW,
    top_n_categories: Optional[int] = DEFAULT_TOP_N_CATEGORIES,
    skip_cleanup: bool = False,
    include_heatmap: bool = True,
    include_total_spend: bool = True,
    include_category_share: bool = True,
    include_customdata: bool = True,
) -> BenchmarkResult:
    if not input_path.exists():
        raise FileNotFoundError(f"Benchmark input {input_path} does not exist.")

    gc.collect()
    started = time.perf_counter()
    txns = generate_spend_charts.load_transactions_from_csv(input_path)
    prepared = generate_spend_charts.prepare_spend_data(
        txns,
        window=window,
        top_n_categories=top_n_categories,
        skip_cleanup=skip_cleanup,
        job_id="benchmark",
    )

    if output_path is None:
        temp_file = tempfile.NamedTemporaryFile(
            prefix="spend_profile_", suffix=".html", delete=False
        )
        output_path = Path(temp_file.name)
        temp_file.close()
    else:
        output_path.parent.mkdir(parents=True, exist_ok=True)

    generate_spend_charts.write_spend_chart(
        prepared,
        output_path,
        window=window,
        include_heatmap=include_heatmap,
        include_total_spend=include_total_spend,
        include_category_share=include_category_share,
        include_customdata=include_customdata,
        job_id="benchmark",
    )
    elapsed = time.perf_counter() - started
    return BenchmarkResult(
        input_path=input_path,
        output_path=output_path,
        rows=len(txns),
        categories=prepared["Category"].nunique() if not prepared.empty else 0,
        elapsed_seconds=elapsed,
        peak_rss_mb=_peak_rss_mb(),
        output_bytes=output_path.stat().st_size if output_path.exists() else 0,
        include_heatmap=include_heatmap,
        include_total_spend=include_total_spend,
        include_category_share=include_category_share,
        include_customdata=include_customdata,
    )


def run_benchmark_matrix(
    *,
    input_path: Path,
    output_dir: Path,
    window: int = DEFAULT_WINDOW,
    top_n_categories: Optional[int] = DEFAULT_TOP_N_CATEGORIES,
    skip_cleanup: bool = False,
) -> list[BenchmarkResult]:
    output_dir.mkdir(parents=True, exist_ok=True)
    results: list[BenchmarkResult] = []
    for include_total_spend in (True, False):
        for include_customdata in (True, False):
            for include_category_share in (True, False):
                variant_output = output_dir / (
                    f"spend_profile_total-{int(include_total_spend)}"
                    f"_share-{int(include_category_share)}"
                    f"_custom-{int(include_customdata)}.html"
                )
                command = [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "--input",
                    str(input_path),
                    "--output",
                    str(variant_output),
                    "--window",
                    str(window),
                    "--no-include-heatmap",
                    (
                        "--include-total-spend"
                        if include_total_spend
                        else "--no-include-total-spend"
                    ),
                    (
                        "--include-category-share"
                        if include_category_share
                        else "--no-include-category-share"
                    ),
                    (
                        "--include-customdata"
                        if include_customdata
                        else "--no-include-customdata"
                    ),
                ]
                if top_n_categories is not None:
                    command.extend(["--top-n-categories", str(top_n_categories)])
                if skip_cleanup:
                    command.append("--skip-cleanup")
                completed = subprocess.run(
                    command,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                payload = json.loads(completed.stdout.strip())
                results.append(
                    BenchmarkResult(
                        input_path=Path(payload["input_path"]),
                        output_path=Path(payload["output_path"]),
                        rows=payload["rows"],
                        categories=payload["categories"],
                        elapsed_seconds=payload["elapsed_seconds"],
                        peak_rss_mb=payload["peak_rss_mb"],
                        output_bytes=payload["output_bytes"],
                        include_heatmap=payload["include_heatmap"],
                        include_total_spend=payload["include_total_spend"],
                        include_category_share=payload["include_category_share"],
                        include_customdata=payload["include_customdata"],
                    )
                )
    return results


def main(argv: Optional[list[str]] = None) -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
    )
    args = build_parser().parse_args(argv)
    input_path = args.input
    if args.refresh_from_sheets:
        input_path = _refresh_cache_from_sheets(args.cache_input)
    else:
        input_path = _resolve_input_path(input_path, args.cache_input)
    if args.sweep_compact_matrix:
        if args.output is None:
            with tempfile.TemporaryDirectory(prefix="spend-bench-") as temp_dir:
                results = run_benchmark_matrix(
                    input_path=input_path,
                    output_dir=Path(temp_dir),
                    window=args.window,
                    top_n_categories=args.top_n_categories,
                    skip_cleanup=args.skip_cleanup,
                )
                print(json.dumps([result.as_dict() for result in results]))
        else:
            results = run_benchmark_matrix(
                input_path=input_path,
                output_dir=args.output.parent,
                window=args.window,
                top_n_categories=args.top_n_categories,
                skip_cleanup=args.skip_cleanup,
            )
            print(json.dumps([result.as_dict() for result in results]))
        return
    result = run_benchmark(
        input_path=input_path,
        output_path=args.output,
        window=args.window,
        top_n_categories=args.top_n_categories,
        skip_cleanup=args.skip_cleanup,
        include_heatmap=args.include_heatmap,
        include_total_spend=args.include_total_spend,
        include_category_share=args.include_category_share,
        include_customdata=args.include_customdata,
    )
    print(json.dumps(result.as_dict(), sort_keys=True))


if __name__ == "__main__":
    main()
