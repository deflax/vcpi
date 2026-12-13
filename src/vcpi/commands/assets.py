"""Shared asset discovery and path resolution for execution and completion."""

import os
from pathlib import Path

from vcpi.paths import config_dir
from vcpi.resources import repo_root


def patches_root(host) -> Path:
    patches_dir = host.patches_dir
    if not patches_dir.is_absolute():
        patches_dir = Path.cwd() / patches_dir
    return patches_dir


def vst_search_dirs() -> list[Path]:
    env_tokens: list[str] = []
    for key in ("VST3_PATH", "VST_PATH"):
        raw = os.environ.get(key)
        if raw:
            env_tokens.extend(part for part in raw.split(os.pathsep) if part)

    candidates = [
        *env_tokens,
        str(Path.cwd()),
        str(repo_root()),
        "~/.vst3",
        "/usr/lib/vst3",
        "/usr/local/lib/vst3",
        "~/Library/Audio/Plug-Ins/VST3",
        "/Library/Audio/Plug-Ins/VST3",
    ]

    found: list[Path] = []
    seen: set[Path] = set()
    for token in candidates:
        path = Path(token).expanduser()
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved in seen:
            continue
        seen.add(resolved)
        if resolved.exists() and resolved.is_dir():
            found.append(resolved)
    return found


def iter_vst_plugin_paths() -> list[Path]:
    plugins: dict[str, Path] = {}
    for base in vst_search_dirs():
        try:
            entries = list(base.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.suffix.lower() != ".vst3":
                continue
            plugins.setdefault(str(entry), entry)
    return sorted(plugins.values(), key=lambda p: p.name.lower())


def resolve_vst_token(token: str) -> str:
    token = token.strip()
    if not token:
        raise ValueError("VST path/name is required")

    path = Path(token).expanduser()
    if path.exists():
        return str(path)

    if token.startswith(("/", "./", "../", "~")):
        return str(path)

    key = token.lower()
    rank = 0
    matches: list[Path] = []
    for candidate in iter_vst_plugin_paths():
        stem, name = candidate.stem.lower(), candidate.name.lower()
        if token == candidate.stem or token == candidate.name:
            priority = 3
        elif key == stem or key == name:
            priority = 2
        elif stem.startswith(key) or name.startswith(key):
            priority = 1
        else:
            continue
        if priority > rank:
            matches.clear()
            rank = priority
        if priority == rank:
            matches.append(candidate)

    if len(matches) == 1:
        return str(matches[0])
    if matches:
        preview = ", ".join(sorted({p.stem for p in matches})[:5])
        raise ValueError(f"ambiguous VST name '{token}' (matches: {preview})")

    return token


def vcv_patch_names(host) -> list[str]:
    root = patches_root(host)
    if not root.exists() or not root.is_dir():
        return []

    patches: list[str] = []
    for patch_file in root.rglob("*.vcv"):
        try:
            rel = patch_file.relative_to(root).as_posix()
        except ValueError:
            continue
        if rel.lower().endswith(".vcv"):
            rel = rel[:-4]
        patches.append(rel)
    return sorted(patches)


def pd_patch_names(host) -> list[str]:
    root = patches_root(host)
    if not root.is_dir():
        return []
    return sorted(
        patch.relative_to(root).with_suffix("").as_posix()
        for patch in root.rglob("*.pd") if patch.is_file()
    )


def vst_names() -> list[str]:
    return sorted({path.stem for path in iter_vst_plugin_paths()})


def sessions_root() -> Path:
    """Return the directory for named sessions."""
    return config_dir() / "sessions"


def resolve_session_path(name: str) -> Path:
    """Resolve a session name to a full path in the sessions directory."""
    filename = name if name.lower().endswith(".json") else f"{name}.json"
    return sessions_root() / filename


def session_names() -> list[str]:
    """List available session names for tab completion."""
    root = sessions_root()
    if not root.exists() or not root.is_dir():
        return []
    return sorted(
        f.stem if f.suffix == ".json" and not f.stem.lower().endswith(".json") else f.name
        for f in root.iterdir()
        if f.suffix.lower() == ".json" and not f.name.startswith(".") and f.is_file()
    )
