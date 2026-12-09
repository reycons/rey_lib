"""Universal JSON-envelope handling for LLM artifact generation.

Provider/model independent. Any LLM generation request that targets a typed
artifact (sql, yaml, python, ...) asks the model to return one standard JSON
envelope:

    {"artifact_type": "<type>", "content": "<artifact>", "notes": []}

The shared layer then strips accidental outer Markdown fencing, parses the
JSON, extracts the ``content`` field, validates it for the artifact type, and
returns only the clean content for writing to the final artifact file.

This module never branches on a specific provider or model. Every provider is
asked for the same envelope, and any provider/model may return it cleanly or
wrapped in fencing — both are normalised here.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Optional, Sequence

from rey_lib.artifacts.errors import ArtifactEnvelopeError

__all__ = [
    "ARTIFACT_MEDIA_TYPES",
    "ARTIFACT_TYPE_FIELD",
    "CONTENT_FIELD",
    "NOTES_FIELD",
    "REJECTION_PREFIX",
    "build_envelope_instruction",
    "extract_artifact",
    "extract_artifact_envelope",
    "extract_declared_artifact",
    "loads_llm_json",
    "media_type_for",
    "permitted_artifact_types",
    "rejection_reason_from_notes",
]

ARTIFACT_TYPE_FIELD = "artifact_type"
CONTENT_FIELD = "content"
NOTES_FIELD = "notes"

#: Canonical artifact types and their presentation media types.
ARTIFACT_MEDIA_TYPES: dict[str, str] = {
    "sql": "text/x-sql",
    "markdown": "text/markdown",
    "json": "application/json",
    "text": "text/plain",
    "python": "text/x-python",
    "yaml": "application/yaml",
    "html": "text/html",
    "xml": "application/xml",
}

# A contract may decline an object by returning the content unchanged and adding
# a notes entry that starts with this prefix. The reason follows the prefix.
REJECTION_PREFIX = "REJECTED"

# An answer whose artifact could not be delivered to its destination carries a notes
# entry starting with this prefix (#1714): it is shown to the reader, never applied.
# The reason follows the prefix.
UNDELIVERED_PREFIX = "UNDELIVERED"

# Artifact types whose extracted content must be plain code/data — no Markdown
# fencing and no leftover JSON-envelope wrapper. Other types (markdown, text,
# html) pass through unvalidated.
_STRICT_ARTIFACT_TYPES = frozenset(
    {"sql", "ddl_commented_sql", "python", "shell", "yaml", "data_engine_yaml",
     "json", "xml", "csv"}
)


def loads_llm_json(text: str) -> Any:
    """Parse model-produced JSON with one shared, provider-neutral policy.

    Literal control characters inside strings are accepted. If a model emits a
    non-JSON escape commonly found in Markdown (for example ``\\_``), only that
    invalid escape marker is protected and parsing is retried. The decoded
    value retains the backslash so Markdown semantics are unchanged.
    """
    try:
        return json.loads(text, strict=False)
    except (json.JSONDecodeError, ValueError) as first_error:
        repaired = _protect_invalid_string_escapes(text)
        try:
            return json.loads(repaired, strict=False)
        except (json.JSONDecodeError, ValueError):
            completed = _complete_truncated_json_document(repaired)
            if completed == repaired:
                raise first_error
            return json.loads(completed, strict=False)


def _protect_invalid_string_escapes(text: str) -> str:
    """Make invalid backslash escapes legal only while inside JSON strings."""
    valid_escapes = frozenset('"\\/bfnrtu')
    output: list[str] = []
    in_string = False
    index = 0
    while index < len(text):
        character = text[index]
        if character == '"' and not in_string:
            in_string = True
            output.append(character)
            index += 1
            continue
        if character == '"' and in_string:
            in_string = False
            output.append(character)
            index += 1
            continue
        if character == "\\" and in_string and index + 1 < len(text):
            escaped = text[index + 1]
            if escaped in valid_escapes:
                output.extend((character, escaped))
                index += 2
                continue
            output.extend(("\\", "\\"))
            index += 1
            continue
        output.append(character)
        index += 1
    return "".join(output)


def _complete_truncated_json_document(text: str) -> str:
    """Close only a final unterminated string and its open JSON containers."""
    stack: list[str] = []
    in_string = False
    index = 0
    while index < len(text):
        character = text[index]
        if in_string and character == "\\" and index + 1 < len(text):
            index += 2
            continue
        if character == '"':
            in_string = not in_string
        elif not in_string and character in "{[":
            stack.append(character)
        elif not in_string and character in "}]":
            expected = "{" if character == "}" else "["
            if not stack or stack[-1] != expected:
                return text
            stack.pop()
        index += 1
    if not in_string:
        return text
    suffix = ['"']
    suffix.extend("}" if opener == "{" else "]" for opener in reversed(stack))
    return text + "".join(suffix)


def media_type_for(artifact_type: str) -> str:
    """The media type of a declared artifact type (``ARTIFACT_MEDIA_TYPES``).

    Raises
    ------
    ArtifactEnvelopeError
        When the type is none the estate defines, naming the ones it does.
    """
    declared = str(artifact_type or "").strip().lower()
    if declared not in ARTIFACT_MEDIA_TYPES:
        raise ArtifactEnvelopeError(
            f"LLM response declared artifact type {artifact_type!r}, which is none of "
            f"{', '.join(ARTIFACT_MEDIA_TYPES)}. No final artifact was written."
        )
    return ARTIFACT_MEDIA_TYPES[declared]


def permitted_artifact_types(media_types: Iterable[str]) -> tuple[str, ...]:
    """The artifact types whose media types are ``media_types``, in the defined order.

    What a destination accepts, said as the types a model may declare: a media
    type no artifact type is contributes none.
    """
    accepted = {str(one) for one in media_types}
    return tuple(kind for kind, media in ARTIFACT_MEDIA_TYPES.items() if media in accepted)


def _permitted(permitted: Sequence[str]) -> tuple[str, ...]:
    """``permitted`` as defined artifact types, or every one when none is given.

    Raises
    ------
    ArtifactEnvelopeError
        When a permitted type is none the estate defines.
    """
    kinds = tuple(str(one).strip().lower() for one in permitted)
    for kind in kinds:
        media_type_for(kind)
    return kinds or tuple(ARTIFACT_MEDIA_TYPES)


def build_envelope_instruction(artifact_type: Optional[str] = None, *,
                               permitted: Sequence[str] = ()) -> str:
    """Return the standard JSON-envelope output instruction for a request.

    Provider/model independent — every provider receives the same instruction
    so the shared layer can extract the artifact uniformly. With no
    ``artifact_type`` the model declares what it produces, as one of
    ``permitted`` -- what the answer's destination accepts -- or, with none
    given, one of ``ARTIFACT_MEDIA_TYPES``.

    Parameters
    ----------
    artifact_type : str, optional
        A requested artifact type (e.g. ``"sql"``); None for the model to declare.
    permitted : Sequence[str]
        The artifact types the model may declare; empty for every defined one.

    Returns
    -------
    str
        Instruction text appended to the user message.
    """
    if artifact_type is None:
        allowed = _permitted(permitted)
        kinds = ", ".join(allowed)
        bound = (f"This answer goes where only {kinds} is accepted: declare "
                 f"{ARTIFACT_TYPE_FIELD} as {' or '.join(allowed)}, and nothing else. "
                 if permitted else "")
        return (
            "\n\nReturn your response as valid JSON only. Use this exact structure:\n"
            "{\n"
            f'  "{ARTIFACT_TYPE_FIELD}": "<what the content is: one of {kinds}>",\n'
            f'  "{CONTENT_FIELD}": "<your whole answer>",\n'
            f'  "{NOTES_FIELD}": []\n'
            "}\n"
            f"Declare in {ARTIFACT_TYPE_FIELD} what your answer is: sql for SQL, "
            "markdown for prose or a formatted report, and so on. "
            + bound +
            f"The {CONTENT_FIELD} field holds the answer only, as that type. "
            f"Do not include Markdown fences inside the {CONTENT_FIELD} field unless "
            f"{ARTIFACT_TYPE_FIELD} is markdown. "
            f"Put anything about the answer that is not the answer in {NOTES_FIELD}; "
            f"to decline, return no answer and a note beginning {REJECTION_PREFIX}: "
            "with the reason."
        )
    at = (artifact_type or "text").lower()
    return (
        "\n\nReturn your response as valid JSON only. Use this exact structure:\n"
        "{\n"
        f'  "{ARTIFACT_TYPE_FIELD}": "{at}",\n'
        f'  "{CONTENT_FIELD}": "<{at.upper()} ONLY>",\n'
        f'  "{NOTES_FIELD}": []\n'
        "}\n"
        f"The {CONTENT_FIELD} field must contain {at} only. "
        "Do not include Markdown fences inside the content field. "
        "Do not include explanations inside the content field. "
        f"Do not include JSON inside the content field unless {ARTIFACT_TYPE_FIELD} "
        "is json."
    )


def extract_artifact(
    raw_response: str | dict[str, Any],
    artifact_type: str,
) -> str:
    """Extract clean artifact content from a JSON-envelope response.

    Thin wrapper over :func:`extract_artifact_envelope` returning the content
    only — preserves the historical signature for existing callers.

    Parameters
    ----------
    raw_response : str
        The model response text (possibly fenced).
    artifact_type : str
        The expected artifact type (e.g. ``"sql"``).

    Returns
    -------
    str
        The clean artifact content, ready to write to the final file.

    Raises
    ------
    ParseFailure
        See :func:`extract_artifact_envelope`.
    """
    content, _notes = extract_artifact_envelope(raw_response, artifact_type)
    return content


def extract_artifact_envelope(
    raw_response: str | dict[str, Any],
    artifact_type: str,
) -> tuple[str, list[Any]]:
    """Extract ``(content, notes)`` from a JSON-envelope response.

    Strips an accidental outer Markdown fence, parses the JSON envelope,
    extracts and validates the ``content`` field, and returns the ``notes`` list
    alongside it. ``notes`` lets a contract carry an out-of-band signal (e.g. a
    rejection reason) without putting it inside the artifact content.

    Parameters
    ----------
    raw_response : str
        The model response text (possibly fenced).
    artifact_type : str
        The expected artifact type (e.g. ``"sql"``).

    Returns
    -------
    tuple[str, list[Any]]
        The clean artifact content and the envelope ``notes`` (empty when
        absent).

    Raises
    ------
    ParseFailure
        If the response cannot be parsed as JSON after fence stripping, the
        ``content`` field is missing, or the extracted content fails artifact
        validation. The original raw response is left untouched for review.
    """
    if isinstance(raw_response, dict):
        envelope = raw_response
    else:
        text = _strip_outer_fence((raw_response or "").strip())
        try:
            envelope = loads_llm_json(text)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ArtifactEnvelopeError(
                "LLM response extraction failed. Expected a JSON envelope with a "
                f"'{CONTENT_FIELD}' field. Artifact type: {artifact_type or 'text'}. "
                f"The raw response was preserved for review. JSON parse error: {exc}"
            ) from exc

    expected_type = (artifact_type or "").lower()
    if (
        isinstance(envelope, dict)
        and CONTENT_FIELD not in envelope
        and expected_type == "sql"
        and isinstance(envelope.get("sql"), str)
    ):
        # SQL callers historically request the narrow {"sql": "..."}
        # envelope. Normalize that established contract here so it receives
        # the same fence stripping and strict artifact validation.
        content = envelope["sql"]
        for _depth in range(3):
            text = _strip_outer_fence(str(content).strip())
            try:
                nested = loads_llm_json(text)
            except (json.JSONDecodeError, ValueError):
                content = text
                break
            if isinstance(nested, dict) and isinstance(nested.get("sql"), str):
                content = nested["sql"]
                continue
            content = text
            break
        envelope = {
            ARTIFACT_TYPE_FIELD: "sql",
            CONTENT_FIELD: content,
            NOTES_FIELD: envelope.get(NOTES_FIELD, []),
        }

    if not isinstance(envelope, dict) or CONTENT_FIELD not in envelope:
        raise ArtifactEnvelopeError(
            "LLM response extraction failed. The JSON response did not contain "
            f"the required field: '{CONTENT_FIELD}'. No final artifact was written."
        )

    content = envelope[CONTENT_FIELD]
    if expected_type == "json":
        # For json artifacts the content may be a JSON-serialisable value.
        content = content if isinstance(content, str) else json.dumps(content, indent=2)
    elif not isinstance(content, str):
        content = str(content)
    content = content.strip()
    if (expected_type in _STRICT_ARTIFACT_TYPES and content.startswith("```")
            and content.endswith("```") and content.count("```") == 2):
        # One outer fence around strict content is formatting (#1714).
        content = _strip_outer_fence(content)

    _validate_content(content, expected_type)

    notes = envelope.get(NOTES_FIELD)
    return content, (notes if isinstance(notes, list) else [])


def extract_declared_artifact(raw_response: str, permitted: Sequence[str] = (), *,
                              require_declaration: bool = False,
                              ) -> tuple[str, str, list[Any]]:
    """Extract ``(artifact_type, content, notes)`` from an envelope whose model
    declared what it produced (``build_envelope_instruction()``).

    The declared type must be one ``ARTIFACT_MEDIA_TYPES`` defines; the content
    is then extracted and validated exactly as :func:`extract_artifact_envelope`
    does for that type.

    An answer that is not a JSON envelope, for a destination that accepts markdown,
    is that markdown artifact (#1714, user 2026-11-28): a plain-markdown answer is
    not refused over its container. A consumer of stored text can require an
    explicit declaration so the original media type is never inferred.

    Raises
    ------
    ArtifactEnvelopeError
        When the response is not a JSON envelope and its destination does not
        accept markdown, declares no type or one the estate does not define, or
        its content fails validation for that type.
    """
    text = _strip_outer_fence((raw_response or "").strip())
    try:
        envelope = loads_llm_json(text)
    except (json.JSONDecodeError, ValueError) as exc:
        # Formatting is absorbed where the artifact is unambiguous (#1714): one
        # envelope behind narration or inside a fence is that envelope; a plain
        # answer is markdown where markdown is accepted.
        envelope = _embedded_envelope(raw_response or "")
        answer = (raw_response or "").strip()
        if (envelope is None and answer and not require_declaration
                and "markdown" in _permitted(permitted)):
            return "markdown", answer, []
        if envelope is not None:
            return _declared(envelope, permitted)
        raise ArtifactEnvelopeError(
            "LLM response extraction failed. Expected a JSON envelope declaring its "
            f"'{ARTIFACT_TYPE_FIELD}'. The raw response was preserved for review. "
            f"JSON parse error: {exc}. "
            # What a correction must return (#1396): the observed fault was a valid
            # envelope behind narration and inside a code fence.
            "Return only the JSON envelope: nothing before or after it, and no code "
            "fence around it."
        ) from exc
    return _declared(envelope, permitted)


def _declared(envelope: Any, permitted: Sequence[str]) -> tuple[str, str, list[Any]]:
    """An envelope's declared type, checked against ``permitted``, with its content."""
    if not isinstance(envelope, dict):
        raise ArtifactEnvelopeError(
            "LLM response extraction failed. The JSON response was not an envelope "
            "object. No final artifact was written."
        )
    declared = str(envelope.get(ARTIFACT_TYPE_FIELD) or "").strip().lower()
    media_type_for(declared)
    allowed = _permitted(permitted)
    if declared not in allowed:
        raise ArtifactEnvelopeError(
            f"LLM response declared artifact type {declared!r}; this answer's destination "
            f"accepts only {', '.join(allowed)}. No final artifact was written."
        )
    content, notes = extract_artifact_envelope(envelope, declared)
    return declared, content, notes


def _embedded_envelope(text: str) -> Optional[dict[str, Any]]:
    """The one envelope inside ``text``, or None when there is none or more than one.

    The model's own envelope, written behind narration or inside a fence: every JSON
    object in the text that declares an artifact type and carries content. More than
    one is ambiguous and recovers nothing.
    """
    decoder = json.JSONDecoder(strict=False)
    found: list[dict[str, Any]] = []
    index = text.find("{")
    while index >= 0:
        try:
            value, end = decoder.raw_decode(text, index)
        except (json.JSONDecodeError, ValueError):
            index = text.find("{", index + 1)
            continue
        if isinstance(value, dict) and ARTIFACT_TYPE_FIELD in value and CONTENT_FIELD in value:
            found.append(value)
        index = text.find("{", end)
    if found:
        return found[0] if len(found) == 1 else None

    # Recover quoted Markdown when its envelope has a single explicit header
    # and a terminal, independently readable notes array. Leave ambiguous
    # boundaries alone and preserve any already escaped characters.
    headers = list(re.finditer(
        r'(?m)^(?P<fence>[ \t]*```(?i:json)?[ \t]*\r?\n)?'
        r'[ \t]*\{\s*"artifact_type"\s*:\s*"markdown"\s*,\s*"content"\s*:\s*"', text,
    ))
    endings = list(re.finditer(r'(?<!\\)"\s*,\s*"notes"\s*:\s*', text))
    if len(headers) != 1 or len(endings) != 1:
        return None
    header, ending = headers[0], endings[0]
    tail = text[ending.end():].rstrip()
    before_fence, _, last_line = tail.rpartition("\n")
    if header.group("fence") and last_line.strip() == "```":
        tail = before_fence.rstrip()
    if header.end() > ending.start() or not tail.endswith("}"):
        return None
    body = text[header.end():ending.start()]
    quoted = re.sub(r'\\.|"', lambda token: r'\"' if token[0] == '"' else token[0],
                    body, flags=re.DOTALL)
    try:
        notes = json.loads(tail[:-1])
        content = loads_llm_json(f'"{quoted}"')
    except (ValueError, RecursionError):
        return None
    if not isinstance(notes, list) or not isinstance(content, str):
        return None
    return {ARTIFACT_TYPE_FIELD: "markdown", CONTENT_FIELD: content, NOTES_FIELD: notes}


def undelivered_reason_from_notes(notes: Sequence[Any]) -> Optional[str]:
    """Why an answer's artifact was not delivered, when ``notes`` says so (#1714)."""
    for note in notes or []:
        if isinstance(note, str) and note.strip().upper().startswith(UNDELIVERED_PREFIX):
            reason = note.strip()[len(UNDELIVERED_PREFIX):].lstrip(": ").strip()
            return reason or "the artifact could not be delivered to its destination"
    return None


def rejection_reason_from_notes(notes: list[Any]) -> Optional[str]:
    """Return a rejection reason when ``notes`` signals a declined object.

    A contract may decline an object by returning the content unchanged and
    adding a notes entry beginning with ``REJECTION_PREFIX`` (e.g.
    ``"REJECTED: object cannot be safely documented"``). The text after the
    prefix (and an optional ``:``) is returned as the reason; ``None`` when no
    note signals rejection.

    Parameters
    ----------
    notes : list[Any]
        The envelope ``notes`` list.

    Returns
    -------
    Optional[str]
        The rejection reason, or None.
    """
    for note in notes or []:
        if isinstance(note, str) and note.strip().upper().startswith(REJECTION_PREFIX):
            reason = note.strip()[len(REJECTION_PREFIX):].lstrip(": ").strip()
            return reason or "object declined by contract"
    return None


def _validate_content(content: str, artifact_type: str) -> None:
    """Validate extracted content for strict artifact types.

    Strict types must not contain Markdown fencing or a leftover JSON-envelope
    wrapper. Non-strict types (markdown, text, html) pass through unvalidated.

    Parameters
    ----------
    content : str
        The extracted content.
    artifact_type : str
        The (lower-cased) artifact type.

    Raises
    ------
    ParseFailure
        If strict content still contains fencing or a JSON wrapper.
    """
    if artifact_type not in _STRICT_ARTIFACT_TYPES:
        return

    if "```" in content:
        raise ArtifactEnvelopeError(
            f"LLM artifact validation failed. Artifact type: {artifact_type}. "
            "Reason: extracted content still contains Markdown fencing. "
            "No final artifact was written."
        )

    head = content.lstrip()[:200]
    if (
        artifact_type != "json"
        and head.startswith("{")
        and f'"{ARTIFACT_TYPE_FIELD}"' in head
    ):
        raise ArtifactEnvelopeError(
            f"LLM artifact validation failed. Artifact type: {artifact_type}. "
            "Reason: extracted content still contains a JSON envelope wrapper. "
            "No final artifact was written."
        )


def _strip_outer_fence(text: str) -> str:
    """Remove a single outer Markdown code fence if present.

    Parameters
    ----------
    text : str
        Response text that may be wrapped in a ``` fence.

    Returns
    -------
    str
        Text with one outer fence removed; unchanged if no leading fence.
    """
    text = text.strip()
    if not text.startswith("```"):
        return text
    lines = text.splitlines()
    inner = lines[1:]  # drop the opening ``` or ```json line
    if inner and inner[-1].strip() == "```":
        inner = inner[:-1]
    return "\n".join(inner).strip()
