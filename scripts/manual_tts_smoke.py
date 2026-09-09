"""Generate one real WAV through Partner's TtsService for manual verification."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from time import perf_counter

from PySide6.QtCore import QCoreApplication, QTimer

from app.services.tts_service import (
    TtsFailure,
    TtsGenerationResult,
    TtsPreloadFailure,
    TtsPreloadResult,
    TtsService,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--reference",
        type=Path,
        default=PROJECT_ROOT / "assets" / "private" / "madoka" / "reference.wav",
    )
    parser.add_argument("--text", default="こんにちは。音声生成の確認です。")
    parser.add_argument("--timeout-seconds", type=float, default=600.0)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument(
        "--preload",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Preload the TTS runtime before the first generate (default: enabled).",
    )
    args = parser.parse_args()

    app = QCoreApplication(sys.argv)
    service = TtsService(generation_timeout_ms=int(args.timeout_seconds * 1000))
    exit_code = 2
    completed = 0
    process_starts = 0
    preload_started_at: float | None = None

    def generate_next() -> None:
        service.generate(
            args.text,
            reference_audio=args.reference,
            settings={},
        )

    def record_process_start() -> None:
        nonlocal process_starts
        process_starts += 1

    def finish_success(result: TtsGenerationResult) -> None:
        nonlocal completed, exit_code
        completed += 1
        timing = result.timing
        print(
            json.dumps(
                {
                    "sequence": completed,
                    "request_id": result.request_id,
                    "output_path": str(result.output_path),
                    "used_seed": result.used_seed,
                    "worker_generation_seconds": result.generation_seconds,
                    "app_tts_elapsed": (
                        timing.app_tts_elapsed_seconds if timing is not None else None
                    ),
                    "request_sequence": (
                        timing.request_sequence if timing is not None else None
                    ),
                    "request_kind": (
                        None
                        if timing is None
                        else "first" if timing.is_first_request else "subsequent"
                    ),
                    "worker_startup_required": (
                        timing.worker_startup_required if timing is not None else None
                    ),
                    "process_starts": process_starts,
                    "app_overhead_seconds": (
                        None
                        if timing is None
                        else timing.app_tts_elapsed_seconds - result.generation_seconds
                    ),
                },
                ensure_ascii=False,
            )
        )
        if completed < max(1, args.repeat):
            QTimer.singleShot(0, generate_next)
        else:
            exit_code = 0
            service.shutdown()

    def finish_failure(failure: TtsFailure) -> None:
        nonlocal exit_code
        print(
            json.dumps(
                {"id": failure.request_id, "code": failure.code, "message": failure.message},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        exit_code = 1
        service.shutdown()

    def finish_preload_success(result: TtsPreloadResult) -> None:
        print(
            json.dumps(
                {
                    "preload_request_id": result.request_id,
                    "preload_ready": True,
                    "already_loaded": result.already_loaded,
                    "preload_elapsed": (
                        None
                        if preload_started_at is None
                        else perf_counter() - preload_started_at
                    ),
                    "process_starts": process_starts,
                },
                ensure_ascii=False,
            )
        )
        QTimer.singleShot(0, generate_next)

    def finish_preload_failure(failure: TtsPreloadFailure) -> None:
        nonlocal exit_code
        print(
            json.dumps(
                {
                    "id": failure.request_id,
                    "code": failure.code,
                    "message": failure.message,
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        exit_code = 1
        service.shutdown()

    service.generation_succeeded.connect(finish_success)
    service.generation_failed.connect(finish_failure)
    service.preload_succeeded.connect(finish_preload_success)
    service.preload_failed.connect(finish_preload_failure)
    service.process_started.connect(record_process_start)
    service.shutdown_finished.connect(app.quit)
    if args.preload:
        preload_started_at = perf_counter()
        QTimer.singleShot(0, lambda: service.preload(args.reference))
    else:
        QTimer.singleShot(0, generate_next)
    app.exec()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
