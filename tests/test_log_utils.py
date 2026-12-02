"""Tests for shared logging setup."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

from tests.conftest import recorded_run  # noqa: F401  (fixture)

from rey_lib.config.bootstrap import build_ctx_for_app
from rey_lib.logs.run_log import RunLogRecord




def test_log_utils_public_api_includes_package_facade_exports() -> None:
    """log_utils.__all__ covers the supported rey_lib.logs facade surface."""
    import rey_lib.logs as logs
    import rey_lib.logs.log_utils as log_utils

    # Names owned by peer modules rather than log_utils itself. The governed
    # file manifest is a separate destination from the application log, so its
    # surface lives in rey_lib.logs.file_manifest, and the run-to-manifest
    # query that joins them lives in rey_lib.logs.run_file_records.
    non_log_utils_exports = {
        # The application logging object owns its own module; it is not part
        # of the log_utils facade (backlog 771).
        "AppLogger",
        "JsonlHandler",
        "run_app_operation",
        "FileManifestError",
        "FileManifestSession",
        "file_manifest_session",
        "log_file_manifest_record",
        "resolve_file_manifest_path",
        "FileHierarchyError",
        "FileHierarchyFeed",
        "FileHierarchyFile",
        "FileHierarchyMutation",
        "FileHierarchyPage",
        "FileHierarchyStage",
        "FileHierarchyStagePage",
        "FileHierarchyFeedSummary",
        "FileHierarchyFeedPage",
        "build_file_hierarchy",
        "build_file_hierarchy_feeds",
        "build_file_hierarchy_feed",
        "build_file_hierarchy_stages",
        # The profile library: a record type, its reader and the presentation
        # it resolves. Reached through rey_lib.logs, and not part of the
        # log_utils facade.
        "PROFILE_RECORD_TYPE",
        "ProfileLibraryError",
        "lookup_profile_record",
        "read_profile_records",
        "resolve_profile_presentation",
        # What a record says about its own content, and the helpers that write
        # it. Part of the record envelope rather than the log_utils facade: a
        # caller classifies a record where it builds one.
        "SENSITIVE_FIELD",
        "classified",
        "sensitive",
    }
    missing = [
        name for name in logs.__all__
        if name not in non_log_utils_exports and name not in log_utils.__all__
    ]
    assert missing == []

    for name in log_utils.__all__:
        assert hasattr(log_utils, name), name


def test_httpx_429_records_are_promoted_to_warning(run_log, recorded_run, tmp_path) -> None:
    """OpenAI/HTTPX 429 messages are warning-level in the run log."""
    ctx = SimpleNamespace(env="test", log_level="INFO", jsonl_ctx_fields=())
    build_ctx_for_app(ctx=ctx, operation="run")

    logger = logging.getLogger("httpx")
    logger.info(
        'HTTP Request: POST https://api.openai.com/v1/chat/completions '
        '"HTTP/1.1 429 Too Many Requests"'
    )

    for handler in logging.getLogger().handlers:
        handler.flush()

    records = [RunLogRecord(row).record()
               for row in ctx.shared_control.run_log_records(ctx.run_id)]
    [record] = [one for one in records if "429 Too Many Requests" in str(one.get("message"))]

    assert record["record_type"] == "WARNING"
    assert record["level"] == "WARNING"
    assert "429 Too Many Requests" in record["message"]






















# ---------------------------------------------------------------------------
# New-contract ctx shapes (no .env, log_path as Path from PathResolver)
# ---------------------------------------------------------------------------

def test_configuration_works_without_env_attribute(run_log, recorded_run, tmp_path) -> None:
    """ctx built via build_ctx_from_path has no .env — must not raise."""
    ctx = SimpleNamespace(log_level="INFO", jsonl_ctx_fields=())
    build_ctx_for_app(ctx=ctx, operation="run")
    logging.getLogger("sample").info("no-env ctx")

    for handler in logging.getLogger().handlers:
        handler.flush()

    messages = [RunLogRecord(row).record().get("message")
                for row in ctx.shared_control.run_log_records(ctx.run_id)]
    assert "no-env ctx" in messages
