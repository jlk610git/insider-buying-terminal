#!/usr/bin/env python3
"""Run the full Insider Buying Terminal ETL pipeline end-to-end."""

import subprocess
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent


def run_step(script_name: str) -> None:
    cmd = [sys.executable, str(SCRIPTS_DIR / script_name)]
    print(f"\n=== Running {script_name} ===", flush=True)
    subprocess.run(cmd, check=True)


def main() -> None:
    run_step("fetch_form4.py")
    run_step("enrich_market_data.py")
    run_step("build_dashboard.py")
    print("\nPipeline complete.", flush=True)


if __name__ == "__main__":
    main()
