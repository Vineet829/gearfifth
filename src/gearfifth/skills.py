"""Discover skill metadata without executing project code."""

from __future__ import annotations

import itertools
import os
import re
from pathlib import Path

from gearfifth.instructions import _preferred, check_file, project_instructions, read_text
from gearfifth.protocol import GearFifthError

MAX_SKILLS = 50
MAX_DESCRIPTION_CHARS = 300
MAX_SKILL_BYTES = 64 * 1024
MAX_CANDIDATES_PER_DIRECTORY = 512


def split_frontmatter(text: str) -> tuple[dict[str, str], str] | None:
    """Parse the existing small scalar/folded frontmatter format, not executable YAML."""
    if not (text.startswith("---\n") or text.startswith("---\r\n")):
        return None
    rest = text.split("\n", 1)[1]
    fields: dict[str, str] = {}
    current = None
    offset = 0
    for raw in rest.splitlines(keepends=True):
        offset += len(raw)
        line = raw.rstrip("\r\n")
        if line.rstrip() == "---":
            return fields, rest[offset:]
        if line.startswith((" ", "\t")):
            if current is not None:
                fields[current] = " ".join(filter(None, [fields[current], line.strip()]))
            continue
        if ":" not in line:
            current = None
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        if value in {">", "|", ">-", "|-", ""}:
            fields[key], current = "", key
        else:
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            fields[key], current = value, None
    return None


def load_skill(file: Path, project: bool, root: Path) -> dict:
    path = check_file(file, project, root)
    text, truncated = read_text(path, MAX_SKILL_BYTES)
    return parse_skill(text, path, truncated=truncated)


def parse_skill(text: str, path: Path, *, truncated: bool = False) -> dict:
    """Parse already bounded instruction data; never load referenced code."""
    frontmatter = split_frontmatter(text)
    if frontmatter is None:
        raise GearFifthError(
            "invalid_arguments", "it has no frontmatter (--- name, description ---)"
        )
    fields, body = frontmatter
    name = fields.get("name", path.parent.name)
    if re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", name) is None:
        raise GearFifthError(
            "invalid_arguments", "its name must use 1 to 64 letters, digits, '.', '_' or '-'"
        )
    description = " ".join(fields.get("description", "").split())
    if not description:
        raise GearFifthError("invalid_arguments", "it has no description")
    if len(description) > MAX_DESCRIPTION_CHARS:
        description = description[: MAX_DESCRIPTION_CHARS - 1] + "…"
    return {
        "name": name,
        "description": description,
        "path": str(path),
        "body": body.strip(),
        "truncated": truncated,
    }


def _project_line(root: Path, home: Path | None, used: int, profiles: int) -> str | None:
    """One line saying what this project gives the model, for the start of a session."""
    parts = []
    loaded = project_instructions(root, home)
    if loaded is None:
        # No start-up load to go by, such as in a test: the readable file.
        guidance = _preferred(root)
        if guidance.is_file() and not guidance.is_symlink() and os.access(guidance, os.R_OK):
            loaded = guidance.name
    if loaded:
        parts.append(loaded)
    if used:
        parts.append(f"{used} skill{'s' if used != 1 else ''}")
    if profiles:
        parts.append(f"{profiles} custom subagent{'s' if profiles != 1 else ''}")
    if not parts:
        return None
    # "AGENTS.md", "AGENTS.md and 3 skills", "AGENTS.md, 3 skills and 2 custom subagents"
    given = " and ".join([", ".join(parts[:-1]), parts[-1]]) if len(parts) > 1 else parts[0]
    return (
        f"From this project: {given}, text for the model that grants no permission "
        "(/status lists skills)"
    )


def load_skills(workspace: Path, home: Path | None = None, profiles: int = 0) -> dict:
    """The user's skills, then the project's that have other names, up to MAX_SKILLS.

    A project skill never replaces the user's own skill of the same name: the
    user's wins, and the session says so in one line. ``notices`` holds the line
    that says what the project gives the model, which is not a warning; it also
    counts the project's custom subagents (``profiles``) that the session uses. When the
    workspace is the home folder, its skills folder is the user's, read once.
    """
    root = Path(workspace).resolve(strict=True)
    mine = Path(home or Path.home())
    scopes: dict[bool, dict[str, dict]] = {False: {}, True: {}}
    # Keep two source directories as evidence; additional duplicates need no stored bodies.
    duplicates: dict[tuple[bool, str], tuple[str, str]] = {}
    warnings = []
    for directory, project in (
        (mine / ".gearfifth/skills", False),
        *([] if mine.resolve() == root else [(root / ".gearfifth/skills", True)]),
    ):
        found = scopes[project]
        try:
            with os.scandir(directory) as entries:
                files = [
                    Path(entry.path) / "SKILL.md"
                    for entry in itertools.islice(entries, MAX_CANDIDATES_PER_DIRECTORY + 1)
                ]
        except OSError:
            continue
        if len(files) > MAX_CANDIDATES_PER_DIRECTORY:
            warnings.append(f"Skipped skills directory {directory}: more than 512 entries")
            continue
        for file in sorted(files):
            if not file.is_file():
                continue
            try:
                skill = load_skill(file, project, root)
                name = skill["name"]
                if name in found:
                    duplicates.setdefault(
                        (project, name), (Path(found[name]["path"]).parent.name, file.parent.name)
                    )
                else:
                    found[name] = skill
            except GearFifthError as error:
                warnings.append(f"Skipped skill {file}: {error.message}")
    user, project = scopes[False], scopes[True]
    # Names that differ only in case are the same skill to a reader.
    folded = {name.casefold() for name in user}
    shadowed = sorted(name for name in project if name.casefold() in folded)
    if shadowed:
        many = len(shadowed) > 1
        warnings.append(
            f"Project skill{'s' if many else ''} {', '.join(shadowed)} not used: your own "
            f"skill{'s' if many else ''} with {'those names' if many else 'that name'} come"
            f"{'' if many else 's'} first"
        )
    # Resolve trust and reserve slots before withholding ambiguous entries.
    names = sorted(user) + sorted(name for name in project if name.casefold() not in folded)
    omitted = names[MAX_SKILLS:]
    omitted_notice = None
    if omitted:
        examples = ", ".join(omitted[:3]) + (", …" if len(omitted) > 3 else "")
        noun = "name" if len(omitted) == 1 else "names"
        omitted_notice = f"Skill catalogue left out {len(omitted)} {noun} ({examples})"
    skills = []
    ambiguous = []
    project_count = 0
    for name in names[:MAX_SKILLS]:
        is_project = name not in user
        directories = duplicates.get((is_project, name))
        if directories:
            scope = "project" if is_project else "personal"
            first, second = directories
            message = (
                f"Skill {name} is ambiguous in the {scope} skills folder "
                f"({ascii(first)}, {ascii(second)}); give the skills distinct names."
            )
            warnings.append(message)
            ambiguous.append(name)
            continue
        skills.append((project if is_project else user)[name])
        project_count += int(is_project)
    if omitted:
        count = (
            f"Only {MAX_SKILLS} skill names fit"
            if ambiguous
            else f"Only {MAX_SKILLS} skills are used"
        )
        warnings.append(
            f"{count}, your own first, each group by name; additional skills were left out"
        )
    line = _project_line(root, home, project_count, profiles)
    return {
        "skills": sorted(skills, key=lambda skill: skill["name"]),
        "ambiguous": ambiguous,
        "omitted_notice": omitted_notice,
        "warnings": warnings,
        "notices": [line] if line else [],
    }
