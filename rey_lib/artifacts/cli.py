"""rey_lib.artifacts — command-line entry point.

Exposes the same artifact-processing formatter outside the pipeline so external
tools (DBeaver external formatter, terminal use, future Rey Console) share one
set of rules. The CLI never calls a formatter engine directly and never reads
config YAML directly — it builds the application context from the installation
config and reads the artifact-processing routing config from the ctx, exactly
like the pipeline.

Usage
-----
    rey-format-sql --config-path <installation config.yaml> [--app rey_console]
                   [--artifact-type sql] [--in-place | --output <path>] <file | ->

Reads from a file (or stdin when the path is ``-``) and writes formatted output
to stdout, an ``--output`` path, or back in place with ``--in-place``.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from rey_lib.artifacts.api import artifact_config_from_ctx, process_artifact
from rey_lib.errors.error_utils import ConfigError
from rey_lib.files import primitive_file_io
from rey_lib.files.file_utils import read_text_file
from rey_lib.logs import AppLogger, record_file_write

_logger = AppLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    """Parse arguments, format the input via the ctx config, and write output.

    Parameters
    ----------
    argv : list[str] | None
        Argument vector (defaults to ``sys.argv[1:]``).

    Returns
    -------
    int
        0 on success. A failure is raised as its AppError (rule 79).
    """
    args = _parse_args(argv)

    # Build the application context from the installation config and read the
    # artifact-processing routing config from it (same source as the pipeline).
    from rey_lib.config.config_utils import build_ctx_from_path  # noqa: PLC0415

    ctx = build_ctx_from_path(args.config_path, app_name=args.app)
    config = artifact_config_from_ctx(ctx)
    if not config:
        # Fatal: raised, not logged -- AppError owns ERROR logging (rule 79).
        raise ConfigError(
            f"no artifact_processing config found in ctx "
            f"(config-path={args.config_path}, app={args.app})"
        )

    # stdin/stdout are streams (no file); actual files go through the shared
    # file utilities so file handling is consistent across the system.
    if args.file == "-":
        content = sys.stdin.read()
    else:
        content = read_text_file(args.file)

    result = process_artifact(content, args.artifact_type, config)

    if args.in_place and args.file != "-":
        primitive_file_io.write_text(Path(args.file), result)
        record_file_write(Path(args.file), reason="format_artifact")
    elif args.output:
        primitive_file_io.write_text(Path(args.output), result)
        record_file_write(Path(args.output), reason="format_artifact")
    else:
        sys.stdout.write(result)
    return 0


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Build and parse the CLI arguments."""
    parser = argparse.ArgumentParser(
        prog="rey-format-sql",
        description="Format a generated artifact through rey_lib.artifacts.",
    )
    parser.add_argument(
        "--config-path", required=True, dest="config_path",
        help="Path to the installation config.yaml (artifact_processing is read "
             "from the resulting ctx).",
    )
    parser.add_argument(
        "--app", default="rey_console",
        help="App whose ctx is built to load shared config (default: rey_console).",
    )
    parser.add_argument(
        "--artifact-type", default="sql", dest="artifact_type",
        help="Artifact type to process (default: sql).",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--in-place", "-i", action="store_true", dest="in_place",
        help="Rewrite the input file in place.",
    )
    group.add_argument(
        "--output", "-o", default="",
        help="Write formatted output to this path instead of stdout.",
    )
    parser.add_argument("file", help="Input file path, or '-' for stdin.")
    return parser.parse_args(argv)


def validate_yaml_main(argv: list[str] | None = None) -> int:
    """Entry point for ``rey-validate-yaml`` — validate a generated YAML artifact.

    Thin wrapper over :func:`main` that defaults ``--artifact-type`` to ``yaml``.
    Reads the artifact via Rey file utilities, parses through config_utils, and
    validates through rey_lib.artifacts. Status/errors go to the Rey logger; the
    validated (unchanged) YAML is echoed to stdout on success.
    """
    raw = list(sys.argv[1:] if argv is None else argv)
    if not any(a == "--artifact-type" or a.startswith("--artifact-type=") for a in raw):
        raw = ["--artifact-type", "yaml", *raw]
    return main(raw)


def validate_config_main(argv: list[str] | None = None) -> int:
    """Entry point for ``rey-validate-config`` — validate effective config.

    Builds the ctx from ``--config-path`` and validates the effective
    artifact_processing routes (engines registered, config_path resolves).
    Returns 0 when valid; an invalid config is raised as one ConfigError.
    """
    parser = argparse.ArgumentParser(
        prog="rey-validate-config",
        description="Validate effective artifact_processing config from ctx.",
    )
    parser.add_argument("--config-path", required=True, dest="config_path")
    parser.add_argument("--app", default="rey_console")
    args = parser.parse_args(argv)

    from rey_lib.artifacts.api import validate_artifact_processing  # noqa: PLC0415
    from rey_lib.config.config_utils import build_ctx_from_path  # noqa: PLC0415

    ctx = build_ctx_from_path(args.config_path, app_name=args.app)
    errors = validate_artifact_processing(ctx)
    if errors:
        # Fatal: one ConfigError carrying every finding (rule 79).
        raise ConfigError(
            f"artifact_processing config invalid ({len(errors)} error(s)): "
            + "; ".join(str(error) for error in errors)
        )
    _logger.info("artifact_processing config valid (config-path=%s)", args.config_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
