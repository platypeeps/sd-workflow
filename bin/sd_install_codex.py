"""The Codex invocation-metadata adapter `sd_install.py` renders skills through (split out by sd:15129).

The one translation the installer makes: Claude's `disable-model-invocation`
frontmatter marker becomes Codex's `agents/openai.yaml` policy. Moved here
whole when the installer passed its line pin; `sd_install` re-exports each name.
"""

from __future__ import annotations

import re


class MetadataRefused(ValueError):
    """Invocation metadata cannot be translated without changing its meaning."""


def metadata_rows(data: bytes, label: str, indent: str = "") -> tuple[list[str], dict]:
    """Read plain block-mapping keys; retain other sections as opaque bytes.

    This is deliberately not YAML. Invocation controls accept lowercase booleans
    and plain keys only. Flow mappings, aliases, quoted keys, and duplicate keys
    refuse instead of acquiring a second interpretation.
    """
    try:
        lines = data.decode("utf-8").splitlines(keepends=True)
    except UnicodeError as error:
        raise MetadataRefused(f"{label}: metadata is not UTF-8") from error
    fields: dict[str, tuple[int, str]] = {}
    for index, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith(indent):
            raise MetadataRefused(f"{label}: unsupported indentation")
        part = line[len(indent):].rstrip("\r\n")
        if part.startswith(" "):
            if not fields:
                raise MetadataRefused(f"{label}: unsupported indentation")
            if next(reversed(fields)) in ("disable-model-invocation", "allow_implicit_invocation"):
                raise MetadataRefused(f"{label}: invocation controls cannot have scalar continuation lines")
            continue
        match = re.fullmatch(r"([a-zA-Z_][\w-]*):(?:[ \t]+(.*))?", part)
        if match is None:
            raise MetadataRefused(f"{label}: unsupported mapping syntax: {part}")
        key, value = match.group(1), match.group(2) or ""
        if key in fields:
            raise MetadataRefused(f"{label}: duplicate {key}")
        fields[key] = (index, value)
    return lines, fields


def invocation_bool(value: str, label: str) -> bool:
    match = re.fullmatch(r"(true|false)(?:[ \t]+#.*)?", value.strip())
    if match is None:
        raise MetadataRefused(f"{label}: expected plain true or false")
    return match.group(1) == "true"


def codex_policy(data: bytes, allow: bool | None) -> bytes:
    """Preserve interface/dependency bytes and insert one compatible policy."""
    lines, fields = metadata_rows(data, "agents/openai.yaml")
    entry = f"  allow_implicit_invocation: {str(allow).lower()}\n"
    if "policy" not in fields:
        if allow is None:
            return data
        separator = b"" if not data or data.endswith(b"\n") else b"\n"
        return data + separator + b"policy:\n" + entry.encode()
    start, value = fields["policy"]
    if value.split("#", 1)[0].strip():
        raise MetadataRefused("agents/openai.yaml: policy requires a block mapping")
    end = min((row[0] for row in fields.values() if row[0] > start), default=len(lines))
    _, policy = metadata_rows("".join(lines[start + 1:end]).encode(), "policy", "  ")
    if "allow_implicit_invocation" in policy:
        actual = invocation_bool(policy["allow_implicit_invocation"][1], "policy")
        if allow is not None and actual != allow:
            raise MetadataRefused("agents/openai.yaml: conflicting invocation policy")
        return data
    if allow is None:
        return data
    if not lines[start].endswith("\n"):
        lines[start] += "\n"
    lines.insert(start + 1, entry)
    return "".join(lines).encode()


def codex_payload(surface) -> tuple[bytes, dict[str, bytes], bool]:
    """Translate only the Claude command marker, never the Markdown body."""
    body = surface.skill.read_bytes()
    extras = {extra.relative: extra.source.read_bytes() for extra in surface.extras}
    if not body.startswith(b"---\n") and not body.startswith(b"---\r\n"):
        return body, extras, False
    match = re.match(br"\A---\r?\n(.*?)^---[ \t]*\r?\n", body, re.M | re.S)
    if match is None:
        raise MetadataRefused(f"{surface.name}: unterminated frontmatter")
    lines, fields = metadata_rows(match.group(1), surface.name)
    marker = fields.get("disable-model-invocation")
    if marker is None:
        if "agents/openai.yaml" in extras:
            codex_policy(extras["agents/openai.yaml"], None)
        return body, extras, False
    index, value = marker
    allow = not invocation_bool(value, surface.name)
    del lines[index]
    body = body[:match.start(1)] + "".join(lines).encode() + body[match.end(1):]
    key = "agents/openai.yaml"
    extras[key] = codex_policy(extras.get(key, b""), allow)
    return body, extras, True
