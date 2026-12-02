"""Sequential batch execution and atomic publication of verified outputs."""

import importlib
import logging
import os
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from config.pipeline import PipelineConfiguration
from config.settings import save_preset, validate
from processing.ffmpeg_runner import CancelledError, FFmpegRunner
from processing.file_naming import eligible, output_path
from processing.trial import TRIAL_OPERATIONS, TrialRange

PRESET_OPERATIONS = frozenset(
    {"dehaze", "enhance", "stabilise", "gamma", "colour", "contrast"}
)


@dataclass(frozen=True)
class JobResult:
    """Per-file outcome suitable for both GUI and programmatic clients."""

    source: Path
    status: str
    message: str
    output: Path | None = None


def publish(temporary: Path, destination: Path, overwrite: bool) -> None:
    """
    Publish a same-filesystem output atomically; no-overwrite resists races.

    :param temporary: Verified temporary output on the destination filesystem.
    :param destination: Path at which the generated output will be written or published.
    :param overwrite: Whether an existing destination may be atomically replaced.
    :raises OSError: If publication fails, including an existing destination when overwrite is
        disabled.
    """
    if overwrite:
        os.replace(temporary, destination)
    else:
        os.link(temporary, destination)
        temporary.unlink()


def run_batch(
    sources: Iterable[Path],
    operation: str,
    settings: dict,
    runner: FFmpegRunner,
    event: Callable[[str, float, str], None],
    stop_on_error: bool = False,
    trial: TrialRange | None = None,
) -> list[JobResult]:
    """
    Process a frozen queue sequentially, preserving source and existing outputs on failure.

    :param sources: Input paths captured before processing starts.
    :param operation: Registered operation name used to select defaults and processing behaviour.
    :param settings: Complete operation settings; validated before use.
    :param runner: FFmpeg runner providing capability checks, probing, execution and cancellation.
    :param event: Callback receiving filename, percentage and message; negative percentages identify
        logs or counts.
    :param stop_on_error: Whether to stop at the first failed file instead of continuing the queue.
    :param trial: Optional single-file interval, independent of reusable settings.
    :return: Per-file outcomes for attempted or skipped files; cancellation leaves later files
        unstarted.
    :raises ValueError: If batch settings are invalid; per-file errors are returned as outcomes.
    """
    settings = validate(operation, settings)
    pipeline = (
        PipelineConfiguration.from_settings(settings)
        if operation == "enhance"
        else None
    )
    keep_motion = (
        pipeline.keeps_motion() if pipeline else settings.get("keep_motion", False)
    )
    queue = tuple(Path(source).absolute() for source in sources)
    if trial is not None and (len(queue) != 1 or operation not in TRIAL_OPERATIONS):
        raise ValueError(
            "Trial mode requires one file and a supported correction operation"
        )

    results = []
    destinations = set()
    source_paths = {str(path.resolve()).casefold() for path in queue}
    logging.getLogger(__name__).info("%s settings: %s", operation, settings)
    for source in queue:
        if runner.cancelled.is_set():
            break

        try:
            if not eligible(source, operation):
                results.append(JobResult(source, "skipped", "Ineligible input"))
                continue

            destination = output_path(source, operation, settings)
            if trial is not None:
                destination = destination.with_stem(destination.stem + trial.suffix())

            key = str(destination.resolve()).casefold()
            if key in source_paths:
                raise ValueError("Output matches a queued source file")

            if key in destinations:
                results.append(
                    JobResult(
                        source, "skipped", "Batch destination collision", destination
                    )
                )
                continue

            destinations.add(key)
            if (destination.exists() or destination.is_symlink()) and not settings[
                "overwrite"
            ]:
                results.append(
                    JobResult(source, "skipped", "Output already exists", destination)
                )
                continue

            preset_destination = destination.with_suffix(".json")
            if (
                operation in PRESET_OPERATIONS
                and (preset_destination.exists() or preset_destination.is_symlink())
                and not settings["overwrite"]
            ):
                raise FileExistsError(f"Preset already exists: {preset_destination}")

            if pipeline:
                effective = settings
                if trial is not None and settings["audio_policy"] == "copy":
                    effective = settings | {"audio_policy": "aac"}

                reason = runner.unavailable(
                    operation, settings["comparison"], effective
                )
            else:
                reason = runner.unavailable(operation, settings["comparison"])

            if reason:
                raise ValueError(reason)

            metadata = runner.probe(source)
            if trial is not None:
                trial.validate(metadata.duration)

            if operation == "snapshot":
                hours, minutes, seconds = settings["timestamp"].split(":")
                if (
                    metadata.duration
                    and int(hours) * 3600 + int(minutes) * 60 + float(seconds)
                    >= metadata.duration
                ):
                    raise ValueError("Snapshot timestamp is beyond the video duration")

            motion_destination = destination.with_suffix(".trf")
            if (
                keep_motion
                and (motion_destination.exists() or motion_destination.is_symlink())
                and not settings["overwrite"]
            ):
                raise FileExistsError(
                    f"Motion data already exists: {motion_destination}"
                )

            with tempfile.TemporaryDirectory(
                prefix=".reefframe-", dir=source.parent
            ) as directory:
                work = Path(directory)
                temporary = work / ("result" + destination.suffix)
                module = importlib.import_module("processing." + operation)
                phases = (
                    module.build_phases(source, temporary, settings)
                    if operation in ("stabilise", "enhance")
                    else [
                        (
                            "Rendering",
                            module.build_arguments(source, temporary, settings),
                        )
                    ]
                )
                for phase_index, (phase, arguments) in enumerate(phases):
                    if trial is not None and "-c:a" in arguments:
                        audio_index = arguments.index("-c:a") + 1
                        if arguments[audio_index] == "copy":
                            arguments[audio_index] = "aac"

                    phase_label = (
                        f"{phase} ({phase_index + 1}/{len(phases)})"
                        if pipeline
                        else phase
                    )
                    event(
                        source.name,
                        phase_index * 99 / len(phases) if pipeline else 0,
                        phase_label,
                    )
                    runner.run(
                        trial.apply(arguments, str(source))
                        if trial is not None
                        else arguments,
                        work,
                        trial.end - trial.start
                        if trial is not None
                        else metadata.duration,
                        lambda percent: event(
                            source.name,
                            (phase_index + percent / 100) * 99 / len(phases)
                            if pipeline
                            else percent,
                            phase_label,
                        ),
                        lambda line: event(source.name, -1, line),
                    )

                if not temporary.is_file() or temporary.stat().st_size == 0:
                    raise ValueError("FFmpeg did not produce a nonempty output")

                runner.probe(temporary)
                if runner.cancelled.is_set():
                    raise CancelledError("Cancelled")

                if operation in PRESET_OPERATIONS:
                    preset_temporary = work / "preset.json"
                    save_preset(preset_temporary, operation, settings)
                    publish(preset_temporary, preset_destination, settings["overwrite"])

                if keep_motion:
                    publish(
                        work / "motion.trf", motion_destination, settings["overwrite"]
                    )

                publish(temporary, destination, settings["overwrite"])

            results.append(
                JobResult(source, "completed", "Created output", destination)
            )
            # Duration-based FFmpeg estimates can stop below 100 even on success.
            event(source.name, 100, "Completed")
        except CancelledError:
            results.append(JobResult(source, "cancelled", "Cancelled"))
            break
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            results.append(JobResult(source, "failed", str(error)))
            event(source.name, -1, str(error))
            if stop_on_error:
                break
        finally:
            counts = {
                status: sum(result.status == status for result in results)
                for status in ("completed", "skipped", "failed", "cancelled")
            }
            event(
                source.name,
                -2,
                " • ".join(f"{count} {status}" for status, count in counts.items()),
            )

    return results
