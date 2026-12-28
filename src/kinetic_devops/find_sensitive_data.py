import os
import base64
import binascii
import re
import argparse
import hashlib
import sys
import subprocess
import zipfile
import io
from typing import List, Tuple, Dict, Any, Optional

import json
from pathlib import Path

try:
    from .auth import KineticConfigManager
except ImportError:
    KineticConfigManager = None

try:
    from .trim_trace_paths import DEFAULT_REDACTIONS_PATH as SITE_FILE_PATH, REDACTIONS_ENV_VAR as SITE_FILE_ENV_VAR
except ImportError:
    SITE_FILE_ENV_VAR = "KINETIC_TRACE_REDACTIONS"
    SITE_FILE_PATH = Path.home() / ".kinetic-devops" / "trace_redactions.json"

# Define generic patterns for sensitive information
GENERIC_PATTERNS = {
    # Look for assignments to variables named like api_key, secret, etc.
    "ASSIGNMENT_SECRET": re.compile(r'(?i)\b(api_key|api_secret|access_token|secret_key)\s*[:=]\s*["\']([^"\']{8,})["\']'),
    # JWTs are fairly distinct (start with ey...)
    "JWT_TOKEN": re.compile(r'["\'](ey[A-Za-z0-9-_=]+\.[A-Za-z0-9-_=]+\.?[A-Za-z0-9-_.+/=]*)["\']'),
    # Generic long hex strings often used for keys (32+ chars)
    "GENERIC_HEX_32": re.compile(r'["\']([a-fA-F0-9]{32,})["\']'),
    # Generic Base64-like strings often used for keys/secrets.
    # Final reporting is filtered through heuristics to suppress identifier noise.
    "GENERIC_BASE64_32": re.compile(r'["\']([A-Za-z0-9+/_-]{24,}={0,2})["\']'),
    "PRIVATE_KEY_BLOCK": re.compile(r'PRIVATE KEY'),  # kd-sensitive-scan-ignore-line[PRIVATE_KEY_BLOCK]: pattern definition, not a secret
    # Internal infrastructure: private (RFC 1918) IPv4 addresses, the tailnet's CGNAT range and IPv6 prefix, and
    # tailnet host names. Shared code and docs should use placeholders (e.g. 192.0.2.x from RFC 5737, example.com).
    "INTERNAL_PRIVATE_IPV4": re.compile(
        r'\b(?:10(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}|192\.168(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){2})\b'
    ),
    "INTERNAL_TAILNET_IPV4": re.compile(r'\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){2}\b'),
    "INTERNAL_TAILNET_IPV6": re.compile(r'(?i)\bfd7a:115c:a1e0:'),
    "INTERNAL_TAILNET_HOST": re.compile(r'(?i)\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net\b'),
}

CAMEL_CASE_RE = re.compile(r'^(?:[A-Z][a-z0-9]+)+(?:[A-Z][a-z0-9]+)*$|^[a-z]+(?:[A-Z][a-z0-9]+)+$')
SNAKE_CASE_RE = re.compile(r'^[A-Za-z]+(?:_[A-Za-z0-9]+)+$')
UPPER_UNDERSCORE_RE = re.compile(r'^[A-Z0-9]+(?:_[A-Z0-9]+)+$')
DASH_SEPARATED_RE = re.compile(r'^[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+$')
PATH_LIKE_RE = re.compile(r'^[A-Za-z0-9./-]+$')
REPEATED_PUNCTUATION_RE = re.compile(r'^[-_=+/]{16,}$')

# Exclusion Lists
WINDOWS_EXCLUDE_DIRS = {"$RECYCLE.BIN", "System Volume Information"}
BUILD_EXCLUDE_DIRS = {"node_modules", "dist", "build", "venv", ".venv", "env", "__pycache__", "bin", "obj"}
METADATA_EXCLUDE_DIRS = {".git", ".vs", ".vscode", ".idea"}
CUSTOM_EXCLUDE_DIRS = {"schemas", "templates", "reports", "Apps", "layers", "temp", "BusyBox-c695", "Win-c695"}

# Combine all exclusions
DEFAULT_EXCLUDE_DIRS = set().union(
    WINDOWS_EXCLUDE_DIRS, 
    BUILD_EXCLUDE_DIRS, 
    METADATA_EXCLUDE_DIRS, 
    CUSTOM_EXCLUDE_DIRS
)

# File extensions to ignore (Binary / Media)
BINARY_EXTENSIONS = {
    '.png', '.jpg', '.jpeg', '.gif', '.ico', '.bmp', '.tiff',
    '.exe', '.dll', '.so', '.dylib', '.bin',
    '.pyc', '.pyo', '.pyd', '.class',
    '.pdf', '.doc', '.docx', '.xls', '.xlsx',
    '.zip', '.tar', '.gz', '.7z', '.rar'
}


class ScanError(RuntimeError):
    """Raised when a requested scan could not complete, so callers can fail closed."""


def _repo_relative_include_path(start_path: str, include_path: str) -> str:
    """Normalize an include path against the git repo root.

    Git diff/log/show output paths are always repo-relative, but callers may pass
    ``include_path`` as an absolute path or one relative to the current working
    directory. Resolving it against the repo root keeps ``_path_is_included``
    matching real scan output instead of silently filtering everything out.
    """
    normalized = _normalize_path_for_match(include_path)
    if normalized in {"", "."}:
        return ""
    try:
        result = subprocess.run(
            ['git', 'rev-parse', '--show-toplevel'],
            cwd=start_path, capture_output=True, text=True, check=True,
        )
        repo_root = result.stdout.strip()
        if not repo_root:
            return normalized
        abs_include = os.path.abspath(include_path)
        rel = os.path.relpath(abs_include, repo_root)
        if rel.startswith(".."):
            return normalized
        return _normalize_path_for_match(rel)
    except Exception:
        return normalized


def _normalize_path_for_match(path: str) -> str:
    """Normalize paths so exclude matching works across Windows/posix styles."""
    value = str(path or "").replace("\\", "/").strip()
    while value.startswith("./"):
        value = value[2:]
    return value.strip("/").lower()


def _normalize_exclude_tokens(exclude_dirs: set) -> set:
    normalized = set()
    for item in exclude_dirs:
        norm = _normalize_path_for_match(item)
        if norm:
            normalized.add(norm)
    return normalized


def _path_is_excluded(path: str, exclude_tokens: set) -> bool:
    norm_path = _normalize_path_for_match(path)
    if not norm_path:
        return False
    parts = [p for p in norm_path.split("/") if p]
    if any(part in exclude_tokens for part in parts):
        return True
    return any(norm_path.startswith(f"{token}/") or norm_path == token for token in exclude_tokens)


def _path_is_included(path: str, include_token: str) -> bool:
    """Return True when a path falls under the explicit scan scope."""
    if not include_token:
        return True
    norm_path = _normalize_path_for_match(path)
    return norm_path == include_token or norm_path.startswith(f"{include_token}/")

def is_text_file(file_path: str) -> bool:
    """Check if a file is text (not binary) by extension and content."""
    # Fast check by extension
    _, ext = os.path.splitext(file_path)
    if ext.lower() in BINARY_EXTENSIONS:
        return False
        
    try:
        with open(file_path, 'rb') as f:
            chunk = f.read(1024)
            return b'\x00' not in chunk
    except Exception:
        return False


def _is_camel_case_token(value: str) -> bool:
    return bool(CAMEL_CASE_RE.fullmatch(str(value or "")))


def _is_snake_case_token(value: str) -> bool:
    token = str(value or "")
    return bool(SNAKE_CASE_RE.fullmatch(token) or UPPER_UNDERSCORE_RE.fullmatch(token))


def _is_dash_separated_token(value: str) -> bool:
    return bool(DASH_SEPARATED_RE.fullmatch(str(value or "")))


def _is_path_like_token(value: str) -> bool:
    token = str(value or "")
    return "/" in token and bool(PATH_LIKE_RE.fullmatch(token))


def _decode_base64_candidate(value: str) -> bytes | None:
    token = str(value or "").strip()
    if not token:
        return None

    normalized = token.replace("-", "+").replace("_", "/")
    remainder = len(normalized) % 4
    if remainder == 1:
        return None
    if remainder:
        normalized += "=" * (4 - remainder)

    try:
        return base64.b64decode(normalized, validate=True)
    except (binascii.Error, ValueError):
        return None


def _should_report_generic_base64(
    value: str,
    include_camel_case: bool = False,
    include_snake_case: bool = False,
    include_dash_separated: bool = False,
    include_path_like: bool = False,
    include_alpha_only: bool = False,
    min_decoded_bytes: int = 12,
) -> bool:
    token = str(value or "").strip()
    if len(token) < 24:
        return False

    is_camel = _is_camel_case_token(token)
    is_snake = _is_snake_case_token(token)
    is_dash = _is_dash_separated_token(token)
    is_path_like = _is_path_like_token(token)
    alpha_only = token.isalpha()
    has_digit = any(ch.isdigit() for ch in token)
    has_base64_symbols = any(ch in "+/=_-" for ch in token)

    if REPEATED_PUNCTUATION_RE.fullmatch(token):
        return False

    if is_camel and not include_camel_case:
        return False
    if is_snake and not include_snake_case:
        return False
    if is_dash and not include_dash_separated:
        return False
    if is_path_like and not include_path_like:
        return False
    if alpha_only and not include_alpha_only and not (is_camel and include_camel_case) and not (is_snake and include_snake_case):
        return False
    if not has_digit and not has_base64_symbols and not include_alpha_only and not (is_camel and include_camel_case) and not (is_snake and include_snake_case):
        return False
    if not has_digit and ("-" in token or "/" in token) and not ("+" in token or "=" in token or "_" in token) and not include_dash_separated and not include_path_like:
        return False

    decoded = _decode_base64_candidate(token)
    if decoded is None:
        return False
    return len(decoded) >= max(1, int(min_decoded_bytes))


# Inline marker, in a comment, for a known false positive on a single line (e.g. a pattern definition or test
# fixture that looks like a secret but isn't). Two forms, both followed by ": reason":
#   MARKER                   hides the guess patterns (GUESS_PATTERNS) on that line, and nothing else
#   MARKER[NAME 2,OTHER]     hides exactly the named patterns, each up to its count (1 if left out)
# With a list: more matches of a kind than listed and all of that kind are reported (the scan can't tell which one
# is new); fewer is a notice; a kind that isn't listed is reported; a list that can't be read is a finding itself.
# Keyring and --custom-pattern matches are never hidden: allow an exact spelling in the site file instead.
# A marker can't be added to a line that is already in history: KNOWN_COMMITTED_LINES below is for those.
SUPPRESS_MARKER = "kd-sensitive-scan-ignore-line"
GUESS_PATTERNS = frozenset({"GENERIC_BASE64_32", "GENERIC_HEX_32"})
BAD_MARKER = "BAD_IGNORE_MARKER"
MARKER_COUNT_NOTICE = "NOTICE_IGNORE_MARKER_COUNT"
MARKER_RE = re.compile(r'(?:#|//|--|/\*|;)\s*' + re.escape(SUPPRESS_MARKER) + r'(?![\w-])(\[[^\]]*\]?)?')
MARKER_ENTRY_RE = re.compile(r'\s*([A-Za-z0-9_]+)(?:\s+(\d+))?\s*')

# False positives already in history, one line of code each: "fingerprint pattern path reason". The fingerprint
# (line_fingerprint) covers the pattern, the path and the exact line but not the commit, so it survives a rebase or
# squash, and the same line edited or in another file is reported again. Used by --history and --commit only; a
# new line needs a marker. --fingerprints prints the values. Never add a line that holds, or held, anything real:
# a hash of a short value can be guessed. Keyring and custom patterns are refused.
KNOWN_COMMITTED_LINES_TEXT = """
f4c243ca58ce6bd717302a3b33fed39c1b04a108b2eb0990670680c647c6cff2 PRIVATE_KEY_BLOCK kinetic_devops/find_sensitive_data.py pattern definition
19e4f48d04a2b2b4a336653033c5a46af679f75933435aed3a3b79f3235c382b GENERIC_BASE64_32 kinetic_devops/find_sensitive_data.py argparse flag name
ea539d3df2abe418ed0bccfb002d3a1a24ac1d5278d650a1278b01ff92e68ee7 PRIVATE_KEY_BLOCK tests/test_sensitive_data_scan_exclusions.py pattern fixture
c1fe262adbd3f0d977477939a17433b462f6dc5c06e43ffcf0543afb20035456 PRIVATE_KEY_BLOCK tests/test_sensitive_data_scan_exclusions.py fixture data
ae209f384589da32edbbc4f4012024bf8fc6832b1c56b090dfb35cb5109da3fd PRIVATE_KEY_BLOCK tests/test_sensitive_data_scan_exclusions.py fixture data
a0ac1b163eeadd7959d0ab4ffcbf4847ea0c76f79a491ee908bf79f83346623e PRIVATE_KEY_BLOCK tests/test_sensitive_data_scan_exclusions.py fixture data
d1fd3e0ffa861bb082d556a8fb7b38f5c320677daba9092e973bf92de176e788 PRIVATE_KEY_BLOCK tests/test_sensitive_data_scan_exclusions.py fixture data
f9f8c2a7691a0196ddfc4c6e310b59da829410878d9545d03937be8961e996a1 PRIVATE_KEY_BLOCK tests/test_sensitive_data_scan_exclusions.py fixture data
"""


def line_fingerprint(pattern_name: str, path: str, line: str) -> str:
    """Commit-independent ID of one pattern on one exact line of one file (line ending left out)."""
    text = "\0".join((pattern_name, path.replace("\\", "/"), line.rstrip("\r\n")))
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _load_known_lines(text: str) -> Dict[str, Tuple[str, str, str]]:
    """{fingerprint: (pattern, path, reason)}; ValueError on an entry that can't be used."""
    known: Dict[str, Tuple[str, str, str]] = {}
    for number, entry in enumerate(filter(None, (e.strip() for e in text.splitlines())), 1):
        fields = entry.split(None, 3)
        if len(fields) != 4 or not re.fullmatch(r"[0-9a-f]{64}", fields[0]):
            raise ValueError(f"known line {number}: expected 'fingerprint pattern path reason'")
        if fields[1] not in GENERIC_PATTERNS:
            raise ValueError(f"known line {number}: only the scanner's own patterns can be listed")
        if fields[0] in known:
            raise ValueError(f"known line {number}: listed twice")
        known[fields[0]] = (fields[1], fields[2], fields[3])
    return known


KNOWN_COMMITTED_LINES = _load_known_lines(KNOWN_COMMITTED_LINES_TEXT)


# Exact, case-sensitive spellings that are let through even though a pattern matches them. Patterns match
# regardless of case, so a sensitive match that is also an ordinary word can be allowed in its harmless
# spellings while every other spelling is still flagged. The list lives in the local site file, never in the code:
# key "sensitive_scan_allow" in $KINETIC_TRACE_REDACTIONS, else ~/.kinetic-devops/trace_redactions.json (the
# same file trim_trace_paths reads). Set by main(); empty means nothing is let through.
SITE_FILE_ALLOW_KEY = "sensitive_scan_allow"
ALLOWED_MATCHES: frozenset = frozenset()


def load_allowed_matches(path: Optional[str] = None) -> frozenset:
    """The allowed spellings from the site file. A missing file or key allows nothing; a file that can't be
    parsed, or a key that isn't a list, raises ValueError so a broken file never silently changes the scan."""
    source = Path(path or os.environ.get(SITE_FILE_ENV_VAR) or SITE_FILE_PATH)
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return frozenset()
    except (OSError, ValueError) as exc:
        raise ValueError(f"can't read the site file {source}: {exc}") from None
    if not isinstance(data, dict):
        raise ValueError(f"the site file {source} must hold a JSON object")
    values = data.get(SITE_FILE_ALLOW_KEY)
    if values is None:
        return frozenset()
    if not isinstance(values, list):
        raise ValueError(f'"{SITE_FILE_ALLOW_KEY}" in {source} must be a list of exact spellings')
    return frozenset(str(v).strip() for v in values if str(v).strip())


def _parse_marker(line: str) -> Optional[Dict[str, Any]]:
    """The line's ignore marker, or None: {"expected": {name: count}, or None for the plain form, "reason", "error"}.
    Error messages never quote the marker, since a line is untrusted text."""
    if SUPPRESS_MARKER not in line:
        return None
    found = list(MARKER_RE.finditer(line))
    if not found:
        return None
    marker: Dict[str, Any] = {"expected": None, "error": "", "reason": ""}
    rest = line[found[0].end():].strip()
    if rest.startswith(":"):
        marker["reason"] = rest[1:].strip()
    if len(found) > 1:
        marker["error"] = "more than one ignore marker on the line"
        return marker
    listed = found[0].group(1)
    if listed is None:
        return marker
    if not listed.endswith("]"):
        marker["error"] = "the pattern list has no closing ]"
        return marker
    expected: Dict[str, int] = {}
    for entry in listed[1:-1].split(","):
        parsed = MARKER_ENTRY_RE.fullmatch(entry)
        if not parsed:
            marker["error"] = "the pattern list must be NAME or NAME COUNT, separated by commas"
        elif parsed.group(1) not in GENERIC_PATTERNS:
            marker["error"] = "unknown pattern in the list (keyring and custom patterns can't be listed)"
        elif parsed.group(1) in expected:
            marker["error"] = "a pattern is listed twice; use NAME COUNT"
        elif parsed.group(2) is not None and int(parsed.group(2)) < 1:
            marker["error"] = "a count must be 1 or more"
        else:
            expected[parsed.group(1)] = int(parsed.group(2) or 1)
        if marker["error"]:
            return marker
    marker["expected"] = expected
    return marker


def _raw_line_matches(
    line: str,
    patterns: Dict[str, re.Pattern],
    generic_base64_options: Dict[str, Any] | None = None,
) -> List[Tuple[str, str]]:
    """Every match on the line, before ignore markers."""
    matches: List[Tuple[str, str]] = []
    options = generic_base64_options or {}
    for pattern_name, regex in patterns.items():
        for match in regex.finditer(line):
            if match.group(0) in ALLOWED_MATCHES:
                continue
            if pattern_name == "GENERIC_BASE64_32":
                candidate = match.group(1) if match.lastindex else match.group(0).strip("\"'")
                if not _should_report_generic_base64(candidate, **options):
                    continue
            matches.append((pattern_name, match.group(0)))
    return matches


def _collect_line_matches(
    line: str,
    patterns: Dict[str, re.Pattern],
    generic_base64_options: Dict[str, Any] | None = None,
) -> List[Tuple[str, str]]:
    findings = _raw_line_matches(line, patterns, generic_base64_options)
    marker = _parse_marker(line)
    if marker is None:
        return findings
    if marker["error"]:
        return [(BAD_MARKER, marker["error"])] + findings
    if marker["expected"] is None:
        return [m for m in findings if m[0] not in GUESS_PATTERNS]
    messages = []
    for name, expected in marker["expected"].items():
        if name not in patterns:   # not looked for here, so the count says nothing
            continue
        count = sum(1 for m in findings if m[0] == name)
        if count <= expected:
            findings = [m for m in findings if m[0] != name]
        if count < expected:
            messages.append((MARKER_COUNT_NOTICE, f"expected {expected} {name}, found {count}"))
    return messages + findings


def _collect_committed_matches(
    line: str,
    patterns: Dict[str, re.Pattern],
    generic_base64_options: Dict[str, Any] | None,
    path: str,
    fingerprints: Optional[Dict[str, Tuple[str, str]]] = None,
) -> List[Tuple[str, str]]:
    """Matches on a line already in history, without KNOWN_COMMITTED_LINES. The fingerprints of the rest are added
    to `fingerprints`, if given, for the scanner's own patterns only."""
    findings = []
    for name, matched_text in _collect_line_matches(line, patterns, generic_base64_options):
        if name in GENERIC_PATTERNS:
            fingerprint = line_fingerprint(name, path, line)
            if fingerprint in KNOWN_COMMITTED_LINES:
                continue
            if fingerprints is not None:
                fingerprints[fingerprint] = (name, path)
        findings.append((name, matched_text))
    return findings


def _git_finding_text(pattern_name: str, matched_text: str, content: str) -> str:
    """What a git scan stores: the start of the line, or the message of a marker finding (which is printed)."""
    return matched_text if pattern_name in (BAD_MARKER, MARKER_COUNT_NOTICE) else content.strip()[:100]


def list_ignored_lines(
    marked: List[Tuple[str, int, str]],
    patterns: Dict[str, re.Pattern],
    generic_base64_options: Dict[str, Any] | None = None,
) -> bool:
    """Print each marked line's place, what its marker hides and why, never the line itself. True if every marker
    can be read and gives a reason."""
    stale = reasonless = bad = 0
    for path, line_num, line in marked:
        marker = _parse_marker(line)
        counts: Dict[str, int] = {}
        for name, _ in _raw_line_matches(line, patterns, generic_base64_options):
            counts[name] = counts.get(name, 0) + 1
        if marker["error"]:
            bad += 1
            hides = f"BAD MARKER: {marker['error']}"
        elif marker["expected"] is None:
            hidden = [f"{n} {c}" for n, c in counts.items() if n in GUESS_PATTERNS]
            stale += not hidden
            hides = ", ".join(hidden) or "nothing (stale)"
        else:
            parts, short, hides_any = [], False, False
            for name, expected in marker["expected"].items():
                count = counts.get(name, 0)
                hides_any = hides_any or 0 < count <= expected
                short = short or (name in patterns and count < expected)
                parts.append(f"{name} {count}" + (f" (expected {expected})" if count != expected else ""))
            stale += short
            hides = ", ".join(parts) if hides_any or not short else "nothing (stale)"
        reason = marker["reason"]
        if not reason:
            reasonless += 1
            reason = "(no reason given)"
        elif _raw_line_matches(reason, patterns, generic_base64_options):
            reason = f"<reason redacted, {len(reason)} chars>"
        print(f"  {path}:{line_num}  {hides}  {reason}")
    print(f"{len(marked)} ignored line{'' if len(marked) == 1 else 's'}: {stale} stale, "
          f"{reasonless} without a reason, {bad} with a bad marker")
    return not (reasonless or bad)


def scan_zip_archive(
    zip_path: str,
    patterns: Dict[str, re.Pattern],
    generic_base64_options: Dict[str, Any] | None = None,
) -> List[Tuple[str, int, str, str]]:
    """Scans files inside a zip archive."""
    findings = []
    try:
        if not zipfile.is_zipfile(zip_path):
            return findings

        with zipfile.ZipFile(zip_path, 'r') as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                
                # Skip common binary extensions inside archives
                if member.filename.lower().endswith(('.png', '.jpg', '.jpeg', '.gif', '.exe', '.dll', '.pyc', '.class')):
                    continue
                
                # Skip very large files inside archives (e.g. > 5MB)
                if member.file_size > 5 * 1024 * 1024:
                    continue

                try:
                    with zf.open(member) as f:
                        text_file = io.TextIOWrapper(f, encoding='utf-8', errors='ignore')
                        for i, line in enumerate(text_file, 1):
                            if len(line) > 500: continue
                            for pattern_name, matched_text in _collect_line_matches(line, patterns, generic_base64_options):
                                findings.append((f"{zip_path}!{member.filename}", i, pattern_name, matched_text))
                except Exception:
                    pass
    except Exception:
        pass
    return findings

def get_sensitive_data_from_keyring() -> Dict[str, re.Pattern]:
    """
    Retrieves sensitive data from the keyring and creates regex patterns.
    """
    patterns = {}
    if not KineticConfigManager:
        return patterns

    try:
        mgr = KineticConfigManager()
        patterns = mgr.get_sensitive_data_patterns()
        if not patterns:
            print("  -> ⚠️  No configurations found in keyring. Only generic patterns will be used.")
            print("     Run 'python -m kinetic_devops.auth store' to add a server configuration.")
        return patterns
    except Exception as e:
        print(f"Could not get sensitive data patterns from auth manager: {e}")
        return patterns

def get_files_to_scan(
    start_path: str, use_gitignore: bool, exclude_dirs: set, tracked_exclude_dirs: Optional[set] = None
) -> List[str]:
    """Generates a list of files to scan.

    Repo scan (git work tree, scan root "."): every tracked file (including newly staged ones) is scanned
    unless an explicit exclude names it; untracked files are not scanned. ``tracked_exclude_dirs`` holds the
    explicit excludes (``None``: use ``exclude_dirs``). Folder names never hide committed content.

    Explicit subpaths and non-git folders are walked, trimmed by ``exclude_dirs`` (built-in name list plus
    explicit excludes): that is how files outside the tracked tree get scanned before they are read.
    """
    file_list = []

    exclude_tokens = _normalize_exclude_tokens(exclude_dirs)
    tracked_tokens = exclude_tokens if tracked_exclude_dirs is None else _normalize_exclude_tokens(tracked_exclude_dirs)

    normalized_start = _normalize_path_for_match(start_path)
    explicit_subpath = normalized_start not in {"", "."}

    # Method 1: Try Git (if requested and available). For explicit subpaths,
    # prefer direct filesystem walk so explicit path selection is honored.
    if use_gitignore and not explicit_subpath:
        try:
            # Check if git is installed and this is a repo
            subprocess.run(['git', 'rev-parse', '--is-inside-work-tree'], cwd=start_path, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            
            # Tracked files only (index, so newly staged files count): untracked files are the exclusion.
            result = subprocess.run(['git', 'ls-files', '-c'], cwd=start_path, capture_output=True, text=True, check=True)
            for line in result.stdout.splitlines():
                if _path_is_excluded(line, tracked_tokens):
                    continue
                full_path = os.path.join(start_path, line)
                if os.path.isfile(full_path):
                    file_list.append(full_path)
            return file_list
        except (FileNotFoundError, subprocess.CalledProcessError):
            pass # Fallback

    # Method 2: os.walk with manual exclusions
    for root, dirs, files in os.walk(start_path):
        dirs[:] = [d for d in dirs if d not in exclude_dirs and not d.startswith('.')]
        for file in files:
            full_path = os.path.join(root, file)
            rel_path = os.path.relpath(full_path, start_path)
            if _path_is_excluded(rel_path, exclude_tokens):
                continue
            file_list.append(full_path)
            
    return file_list

def scan_git_history(
    start_path: str,
    patterns: Dict[str, re.Pattern],
    exclude_dirs: set,
    include_path: str = ".",
    generic_base64_options: Dict[str, Any] | None = None,
    fingerprints: Optional[Dict[str, Tuple[str, str]]] = None,
) -> List[Tuple[str, int, str, str]]:
    """Scans git history (patches) for sensitive data."""
    findings = []
    print("Scanning git history (this may take a moment)...")
    exclude_tokens = _normalize_exclude_tokens(exclude_dirs)
    include_token = _repo_relative_include_path(start_path, include_path)
    try:
        # Scan patches without context lines
        cmd = ['git', 'log', '-p', '--unified=0']
        process = subprocess.Popen(cmd, cwd=start_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace')
        
        current_commit = "Unknown"
        current_file = "Unknown"
        for line in process.stdout:
            if line.startswith("commit "):
                current_commit = line.strip().split(" ")[1]
                continue
            if line.startswith("diff --git"):
                current_file = line.split(" b/")[-1].strip()
                continue
            
            # Only check added lines
            if not line.startswith('+'): continue
            if _path_is_excluded(current_file, exclude_tokens):
                continue
            if not _path_is_included(current_file, include_token):
                continue
                
            content = line[1:]
            for pattern_name, matched_text in _collect_committed_matches(
                    content, patterns, generic_base64_options, current_file, fingerprints):
                findings.append((f"COMMIT: {current_commit} ({current_file})", 0, pattern_name, _git_finding_text(pattern_name, matched_text, content)))
                    
        process.wait()
        if process.returncode != 0:
            stderr_output = process.stderr.read() if process.stderr else ""
            raise ScanError(f"git log exited {process.returncode}: {stderr_output}")
    except ScanError:
        raise
    except Exception as e:
        raise ScanError(f"Error scanning git history: {e}") from e
    return findings

def scan_git_diff(
    start_path: str,
    patterns: Dict[str, re.Pattern],
    exclude_dirs: set,
    staged: bool = False,
    include_path: str = ".",
    generic_base64_options: Dict[str, Any] | None = None,
) -> List[Tuple[str, int, str, str]]:
    """Scans git diffs (staged or unstaged) for sensitive data."""
    findings = []
    diff_type = "staged" if staged else "unstaged"
    print(f"Scanning {diff_type} git changes...")
    exclude_tokens = _normalize_exclude_tokens(exclude_dirs)
    include_token = _repo_relative_include_path(start_path, include_path)
    try:
        # Scan diffs without context lines to isolate added secrets
        cmd = ['git', 'diff', '--unified=0']
        if staged:
            cmd.append('--cached')
        
        process = subprocess.Popen(cmd, cwd=start_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace')
        
        current_file = "Unknown"
        for line in process.stdout:
            if line.startswith("diff --git"):
                # Extract filename from: diff --git a/path/to/file b/path/to/file
                current_file = line.split(" b/")[-1].strip()
                continue
            
            # Only check added lines (+) that are not metadata (+++)
            if line.startswith('+') and not line.startswith('+++'):
                if _path_is_excluded(current_file, exclude_tokens):
                    continue
                if not _path_is_included(current_file, include_token):
                    continue
                content = line[1:]
                if len(content) > 500: continue
                for pattern_name, matched_text in _collect_line_matches(content, patterns, generic_base64_options):
                    findings.append((f"DIFF ({diff_type}): {current_file}", 0, pattern_name, _git_finding_text(pattern_name, matched_text, content)))
        process.wait()
        if process.returncode != 0:
            stderr_output = process.stderr.read() if process.stderr else ""
            raise ScanError(f"git diff exited {process.returncode}: {stderr_output}")
    except ScanError:
        raise
    except Exception as e:
        raise ScanError(f"Error scanning git diff: {e}") from e
    return findings

def scan_git_commit(
    start_path: str,
    commit_hash: str,
    patterns: Dict[str, re.Pattern],
    exclude_dirs: set,
    include_path: str = ".",
    generic_base64_options: Dict[str, Any] | None = None,
    fingerprints: Optional[Dict[str, Tuple[str, str]]] = None,
) -> List[Tuple[str, int, str, str]]:
    """Scans a specific git commit for sensitive data."""
    findings = []
    print(f"Scanning commit {commit_hash}...")
    exclude_tokens = _normalize_exclude_tokens(exclude_dirs)
    include_token = _repo_relative_include_path(start_path, include_path)
    try:
        cmd = ['git', 'show', '--unified=0', commit_hash]
        process = subprocess.Popen(cmd, cwd=start_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace')
        
        current_file = "Unknown"
        for line in process.stdout:
            if line.startswith("diff --git"):
                current_file = line.split(" b/")[-1].strip()
                continue
            
            if line.startswith('+') and not line.startswith('+++'):
                if _path_is_excluded(current_file, exclude_tokens):
                    continue
                if not _path_is_included(current_file, include_token):
                    continue
                content = line[1:]
                if len(content) > 500: continue
                for pattern_name, matched_text in _collect_committed_matches(
                    content, patterns, generic_base64_options, current_file, fingerprints):
                    findings.append((f"COMMIT: {commit_hash[:7]} ({current_file})", 0, pattern_name, _git_finding_text(pattern_name, matched_text, content)))
        process.wait()
        if process.returncode != 0:
            stderr_output = process.stderr.read() if process.stderr else ""
            raise ScanError(f"Error scanning commit {commit_hash}: {stderr_output}")
    except ScanError:
        raise
    except Exception as e:
        raise ScanError(f"Error scanning commit {commit_hash}: {e}") from e
    return findings

def scan_git_stashes(
    start_path: str,
    patterns: Dict[str, re.Pattern],
    exclude_dirs: set,
    include_path: str = ".",
    generic_base64_options: Dict[str, Any] | None = None,
) -> List[Tuple[str, int, str, str]]:
    """Scans all git stashes for sensitive data."""
    findings = []
    print("Scanning git stashes...")
    exclude_tokens = _normalize_exclude_tokens(exclude_dirs)
    include_token = _repo_relative_include_path(start_path, include_path)
    try:
        stash_list_result = subprocess.run(['git', 'stash', 'list'], cwd=start_path, capture_output=True, text=True)
        if stash_list_result.returncode != 0:
            print("  No stashes found to scan.")
            return findings

        stashes = [line.split(':')[0] for line in stash_list_result.stdout.splitlines()]
        if not stashes:
            print("  No stashes found to scan.")
            return findings

        for stash_ref in stashes:
            print(f"  - Scanning {stash_ref}...")
            cmd = ['git', 'stash', 'show', '-p', '--unified=0', stash_ref]
            process = subprocess.Popen(cmd, cwd=start_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace')
            
            current_file = "Unknown"
            for line in process.stdout:
                if line.startswith("diff --git"):
                    current_file = line.split(" b/")[-1].strip()
                    continue
                
                if line.startswith('+') and not line.startswith('+++'):
                    if _path_is_excluded(current_file, exclude_tokens):
                        continue
                    if not _path_is_included(current_file, include_token):
                        continue
                    content = line[1:]
                    if len(content) > 500: continue
                    for pattern_name, matched_text in _collect_line_matches(content, patterns, generic_base64_options):
                        findings.append((f"STASH: {stash_ref} ({current_file})", 0, pattern_name, _git_finding_text(pattern_name, matched_text, content)))
            process.wait()
            if process.returncode != 0:
                stderr_output = process.stderr.read() if process.stderr else ""
                raise ScanError(f"git stash show {stash_ref} exited {process.returncode}: {stderr_output}")
    except ScanError:
        raise
    except Exception as e:
        raise ScanError(f"Error scanning git stashes: {e}") from e
    return findings

def find_sensitive_data(
    files: List[str],
    all_patterns: Dict[str, re.Pattern],
    generic_base64_options: Dict[str, Any] | None = None,
    marked: Optional[List[Tuple[str, int, str]]] = None,
) -> List[Tuple[str, int, str, str]]:
    """Scans the provided list of files. Lines with an ignore marker are added to `marked`, if given (not inside
    archives)."""
    findings = []
    
    for file_path in files:
        if file_path.lower().endswith('.zip'):
            findings.extend(scan_zip_archive(file_path, all_patterns, generic_base64_options=generic_base64_options))
            continue

        if not is_text_file(file_path):
            continue
            
        try:
            with open(file_path, "r", encoding="utf-8", errors='ignore') as f:
                for i, line in enumerate(f, 1):
                    # Skip minified lines
                    if len(line) > 500: continue
                    if marked is not None and _parse_marker(line):
                        marked.append((file_path, i, line))

                    for pattern_name, matched_text in _collect_line_matches(line, all_patterns, generic_base64_options):
                        findings.append((file_path, i, pattern_name, matched_text))
        except Exception:
            pass
    return findings


def _resolve_scan_files(
    scan_path: str, explicit_file: str, use_gitignore: bool, exclude_dirs: set,
    tracked_exclude_dirs: Optional[set] = None,
) -> List[str]:
    # A file named on the command line is always scanned unless an explicit --exclude names it:
    # the built-in name list is for trimming directory walks, not for overriding a direct request.
    named_excludes = exclude_dirs if tracked_exclude_dirs is None else tracked_exclude_dirs
    target_file = str(explicit_file or "").strip()
    if target_file:
        if not os.path.isfile(target_file):
            return []
        if _path_is_excluded(os.path.basename(target_file), _normalize_exclude_tokens(named_excludes)):
            return []
        return [target_file]

    if os.path.isfile(scan_path):
        if _path_is_excluded(os.path.basename(scan_path), _normalize_exclude_tokens(named_excludes)):
            return []
        return [scan_path]

    return get_files_to_scan(
        scan_path, use_gitignore=use_gitignore, exclude_dirs=exclude_dirs, tracked_exclude_dirs=tracked_exclude_dirs
    )

def _shown(pattern_name: str, match: str) -> str:
    """How a finding is printed: marker messages as they are, everything else redacted."""
    return match if pattern_name in (BAD_MARKER, MARKER_COUNT_NOTICE) else f"Match: <redacted, {len(match)} chars>"


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Scan for sensitive data in the project.\n"
            "Read-only scan of files (and optionally git history, diffs, a commit or stashes) for generic\n"
            "secret patterns, Base64 blobs, custom regexes and values derived from the saved Kinetic\n"
            "environments in the keyring (hostnames, API keys, company IDs). Findings are listed by file and\n"
            "line with the matched text redacted. Reading the keyring may prompt for the vault passphrase;\n"
            "use --no-keyring to skip it."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  python -m kinetic_devops.find_sensitive_data --path . --fail-on-findings\n"
            "  python -m kinetic_devops.find_sensitive_data --staged --fail-on-findings   # pre-commit style\n"
            "  python -m kinetic_devops.find_sensitive_data --file some_export.json --no-keyring"
        ),
    )
    parser.add_argument("--path", metavar="DIR", default=".", help="The directory path to scan (default: current directory).")
    parser.add_argument("--file", metavar="FILE", default="", help="A single file to scan instead of a directory.")
    parser.add_argument("--no-gitignore", action="store_true", help="Do not use .gitignore for file exclusion.")
    parser.add_argument("--ignore-defaults", action="store_true", help="Ignore the default exclusion lists (build, metadata, etc.).")
    parser.add_argument("--exclude", nargs='+', default=[], help="Additional directories to exclude.")

    # Pattern Control
    parser.add_argument("--no-keyring", action="store_true", help="Disable scanning for secrets from the keyring (enabled by default).")
    parser.add_argument("--no-generic-base64", action="store_true", help="Disable scanning for generic Base64 patterns.")
    parser.add_argument("--include-camel-case-base64", action="store_true", help="Include CamelCase and PascalCase tokens in generic Base64 matching.")  # kd-sensitive-scan-ignore-line: argparse flag name, not a secret
    parser.add_argument("--include-snake-case-base64", action="store_true", help="Include snake_case and UPPER_UNDERSCORE tokens in generic Base64 matching.")  # kd-sensitive-scan-ignore-line: argparse flag name, not a secret
    parser.add_argument("--include-dash-separated-base64", action="store_true", help="Include dash-separated identifier tokens in generic Base64 matching.")  # kd-sensitive-scan-ignore-line: argparse flag name, not a secret
    parser.add_argument("--include-path-like-base64", action="store_true", help="Include path-like slash-separated tokens in generic Base64 matching.")  # kd-sensitive-scan-ignore-line: argparse flag name, not a secret
    parser.add_argument("--include-alpha-only-base64", action="store_true", help="Include alphabetic-only tokens in generic Base64 matching.")  # kd-sensitive-scan-ignore-line: argparse flag name, not a secret
    parser.add_argument("--base64-min-decoded-bytes", type=int, default=12, help="Minimum decoded byte length required for generic Base64 findings.")  # kd-sensitive-scan-ignore-line: argparse flag name, not a secret
    parser.add_argument("--custom-pattern", nargs='+', default=[], help="Define one or more custom regex patterns to scan for.")

    # Git Scanning Modes
    parser.add_argument("--history", action="store_true", help="Also scan git history (commits).")
    parser.add_argument("--diff", action="store_true", help="Scan unstaged git changes.")
    parser.add_argument("--staged", action="store_true", help="Scan staged git changes.")
    parser.add_argument("--commit", help="Scan a specific git commit hash.")
    parser.add_argument("--git-stash", action="store_true", help="Scan all git stashes.")
    parser.add_argument("--fail-on-findings", action="store_true", help="Exit with code 1 when findings are detected.")
    parser.add_argument("--fingerprints", action="store_true",
                        help="With --history or --commit: also print the fingerprint of each finding, for "
                             "KNOWN_COMMITTED_LINES. Keyring and custom patterns get none.")
    parser.add_argument("--list-ignored", action="store_true",
                        help="List the lines with an ignore marker, what each marker hides and its reason, and the "
                             "known lines in history, then exit "
                             "(no git scans). With --fail-on-findings, exit 1 if a marker is bad or has no reason.")
    args = parser.parse_args()

    # --- Build Patterns ---
    custom_patterns = {}
    if not args.no_keyring:
        print("Getting sensitive data from keyring...")
        custom_patterns.update(get_sensitive_data_from_keyring())
        print(f"Found {len(custom_patterns)} sensitive data patterns from keyring.")

    if args.custom_pattern:
        for i, pattern_str in enumerate(args.custom_pattern):
            try:
                custom_patterns[f"CUSTOM_PATTERN_{i+1}"] = re.compile(pattern_str)
                print(f"✅ Added custom pattern: {pattern_str}")
            except re.error as e:
                print(f"❌ Error compiling custom pattern '{pattern_str}': {e}")

    global ALLOWED_MATCHES
    try:
        ALLOWED_MATCHES = load_allowed_matches()
    except ValueError as exc:
        print(f"❌ {exc}")
        return 1
    if ALLOWED_MATCHES:
        # The count only: the spellings themselves hint at what they stand in for.
        print(f"Allowed exact spellings from the site file: {len(ALLOWED_MATCHES)}")

    all_patterns = {**GENERIC_PATTERNS, **custom_patterns}
    generic_base64_options = {
        "include_camel_case": bool(args.include_camel_case_base64),
        "include_snake_case": bool(args.include_snake_case_base64),
        "include_dash_separated": bool(args.include_dash_separated_base64),
        "include_path_like": bool(args.include_path_like_base64),
        "include_alpha_only": bool(args.include_alpha_only_base64),
        "min_decoded_bytes": int(args.base64_min_decoded_bytes),
    }

    if args.no_generic_base64:
        all_patterns.pop("GENERIC_BASE64_32", None)
        print("ℹ️  Generic Base64 pattern scanning is disabled.")

    # --- Configure Exclusions ---
    # In the repo, a file is scanned unless it is untracked or explicitly excluded (--exclude): tracked files and
    # every git scan (staged, diff, commit, history, stash) are what commits and pushes carry, so a folder that
    # happens to be called e.g. "reports" or "temp" never hides them. The built-in name list only trims walks of
    # explicit subpaths and non-git folders.
    explicit_excludes = set(args.exclude)
    if args.ignore_defaults:
        exclude_dirs = set(explicit_excludes)
    else:
        exclude_dirs = DEFAULT_EXCLUDE_DIRS.union(explicit_excludes)

    # --- Transparency Log ---
    print("\n--- Scan Configuration ---")
    if not args.no_gitignore:
        print("Mode: .gitignore is ENABLED (recursively respects all .gitignore files).")
    else:
        print("Mode: .gitignore is DISABLED.")
    
    if args.ignore_defaults:
        print("Default Exclusions: IGNORED.")
    
    if exclude_dirs:
        print(f"Exclusions when walking a folder (non-git or explicit subpath): {sorted(list(exclude_dirs))}")
    print(f"Repo scan: tracked files only; explicit exclusions: {sorted(explicit_excludes) or 'none'}")
    print("--------------------------\n")
    
    # --- Run Scans ---
    findings = []

    scan_target = args.file.strip() or args.path
    if args.file.strip():
        print(f"Gathering file {args.file}...")
    else:
        print(f"Gathering files in {args.path}...")

    files = _resolve_scan_files(
        args.path, args.file, use_gitignore=not args.no_gitignore, exclude_dirs=exclude_dirs,
        tracked_exclude_dirs=explicit_excludes,
    )
    print(f"Scanning {len(files)} files...")
    marked: List[Tuple[str, int, str]] = []
    findings.extend(find_sensitive_data(files, all_patterns, generic_base64_options=generic_base64_options, marked=marked))
    if args.list_ignored:
        print("\nLines with an ignore marker (what it hides, reason):")
        all_good = list_ignored_lines(marked, all_patterns, generic_base64_options)
        print(f"\nKnown lines in history (--history and --commit skip them): {len(KNOWN_COMMITTED_LINES)}")
        for fingerprint, (name, path, reason) in KNOWN_COMMITTED_LINES.items():
            print(f"  {fingerprint[:12]}  {name}  {path}  {reason}")
        return 1 if args.fail_on_findings and not all_good else 0
    if marked:
        print(f"Ignored by marker: {len(marked)} line{'' if len(marked) == 1 else 's'} (--list-ignored shows them)")

    scan_failures = []
    fingerprints: Dict[str, Tuple[str, str]] = {}

    def _run_git_scan(fn, *fn_args, **fn_kwargs):
        try:
            findings.extend(fn(*fn_args, **fn_kwargs))
        except ScanError as e:
            print(f"❌ {e}")
            scan_failures.append(str(e))

    if args.history:
        _run_git_scan(
            scan_git_history,
            args.path,
            all_patterns,
            exclude_dirs=explicit_excludes,
            include_path=args.path,
            generic_base64_options=generic_base64_options,
            fingerprints=fingerprints,
        )

    if args.diff:
        _run_git_scan(
            scan_git_diff,
            args.path,
            all_patterns,
            exclude_dirs=explicit_excludes,
            staged=False,
            include_path=args.path,
            generic_base64_options=generic_base64_options,
        )

    if args.staged:
        _run_git_scan(
            scan_git_diff,
            args.path,
            all_patterns,
            exclude_dirs=explicit_excludes,
            staged=True,
            include_path=args.path,
            generic_base64_options=generic_base64_options,
        )

    if args.commit:
        _run_git_scan(
            scan_git_commit,
            args.path,
            args.commit,
            all_patterns,
            exclude_dirs=explicit_excludes,
            include_path=args.path,
            generic_base64_options=generic_base64_options,
            fingerprints=fingerprints,
        )

    if args.git_stash:
        _run_git_scan(
            scan_git_stashes,
            args.path,
            all_patterns,
            exclude_dirs=explicit_excludes,
            include_path=args.path,
            generic_base64_options=generic_base64_options,
        )

    if args.fingerprints:
        print("\nFingerprints (only for a confirmed false positive):")
        for fingerprint, (name, path) in fingerprints.items():
            print(f"  {fingerprint} {name} {path}")

    if scan_failures and args.fail_on_findings:
        print(f"\n❌ {len(scan_failures)} requested scan(s) could not complete; failing closed.")
        return 1

    # --- Report Findings ---
    # NOTICE_* patterns flag things worth reviewing (e.g. internal environment
    # nicknames) but never fail the scan.
    notices = [f for f in findings if str(f[2]).startswith("NOTICE_")]
    findings = [f for f in findings if not str(f[2]).startswith("NOTICE_")]
    if notices:
        print("\nNotices (review; these do not fail the scan):")
        for location, line_num, pattern, match in notices:
            loc_str = f"{location}:{line_num}" if line_num > 0 else location
            print(f"  - {loc_str} [{pattern}]\n    {_shown(pattern, match)}")
    if findings:
        print("\nSensitive data found:")
        for location, line_num, pattern, match in findings:
            loc_str = f"{location}:{line_num}" if line_num > 0 else location
            print(f"  - {loc_str} [{pattern}]\n    {_shown(pattern, match)}")
        if args.fail_on_findings:
            return 1
    else:
        print("\nNo sensitive data found.")

    # --- Final Tip ---
    git_scans_performed = args.history or args.diff or args.staged or args.commit or args.git_stash
    if not git_scans_performed:
        print("\nℹ️  Tip: To scan git history, use --history, --diff, --staged, --commit <hash>, or --git-stash.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
