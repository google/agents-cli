# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""A custom logo for ACC, set when the hub starts or when `hub deploy` builds the image.

`load_logo` reads a file or downloads a URL once, checks it, and returns the
bytes. The hub keeps them and serves them at `/brand/logo` from its own origin,
so a viewer never contacts another site and the logo can't change while the hub
runs. The session names it as `brand.logo`.
"""

from __future__ import annotations

import hashlib
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import click

from google.agents.cli._text import is_material_symbol

LOGO_PATH = "/brand/logo"
EXTENSION_LOGO_PREFIX = "/brand/extensions/"
MAX_LOGO_BYTES = 256 * 1024
MAX_ICON_BYTES = 64 * 1024
MAX_EXTENSION_ICONS = 32
ENV_LOGO = "ACC_LOGO"
LOGO_HELP = (
    "Logo to show in place of the ADK mark: a PNG, SVG or WebP file, or an https "
    "URL, up to 256 KB. A URL is downloaded once, when the command runs; the hub "
    "serves the copy from its own address. An SVG is shown only as an image. "
    "The ACC_LOGO environment variable sets it too; the flag wins."
)
# The headers of the logo's own reply; an SVG must never run as a page.
SVG_POLICY = "default-src 'none'; style-src 'unsafe-inline'; sandbox"

_DOWNLOAD_TIMEOUT = (5, 15)
# The timeout is per read; this caps the whole download.
_DOWNLOAD_SECONDS = 30
_MAX_REDIRECTS = 5
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
_SVG_NAMESPACE = "{http://www.w3.org/2000/svg}svg"
_KINDS = "a PNG, SVG or WebP image"
_EXT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_ICON_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_EXT_LOGO_PATH_RE = re.compile(r"^/brand/extensions/([a-z0-9][a-z0-9._-]{0,63})/logo$")
_EXT_ICON_PATH_RE = re.compile(
    r"^/brand/extensions/([a-z0-9][a-z0-9._-]{0,63})/icons/([a-z0-9][a-z0-9_-]{0,63}?)(-dark)?$"
)
_SVG_FORBIDDEN_TAGS = frozenset(
    {
        "script",
        "foreignobject",
        "iframe",
        "object",
        "embed",
        "animate",
        "animatemotion",
        "animatetransform",
        "set",
        "a",
    }
)
_CSS_URL_RE = re.compile(r"url\(\s*(['\"]?)([^)'\"]*)\1\s*\)", re.IGNORECASE)
_EXTENSION_LOGO_CANDIDATES = ("ui/logo.svg", "ui/logo.png")
_EXTENSION_ICON_EXTS = (".svg", ".png", ".webp")
_ICON_LICENSE_NAMES = frozenset(
    {"LICENSE", "LICENSE.txt", "LICENSE.md", "NOTICE", "NOTICE.txt", "NOTICE.md"}
)


@dataclass(frozen=True)
class Logo:
    data: bytes
    content_type: str

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.data).hexdigest()[:16]

    @property
    def etag(self) -> str:
        return f'"{self.digest}"'

    @property
    def url(self) -> str:
        """Where the page loads it; the hash changes with the bytes, so it can be kept for good."""
        return f"{LOGO_PATH}?v={self.digest}"


def is_url(source: str) -> bool:
    return bool(_SCHEME.match(source))


def load_logo(source: str) -> Logo:
    """The checked logo from a file path or an https URL; a ClickException names what is wrong."""
    if is_url(source):
        data = _download(source)
    else:
        data = _read_file(source)
    return Logo(data, _content_type(source, data))


def with_brand(session: Mapping[str, Any], logo: Logo | None) -> dict[str, Any]:
    """The session document, naming the logo when there is one."""
    body = dict(session)
    if logo is not None:
        body["brand"] = {"logo": logo.url}
    return body


def _refuse(source: str, why: str) -> click.ClickException:
    return click.ClickException(f"Logo {source}: {why}")


def _too_big(source: str, max_bytes: int = MAX_LOGO_BYTES) -> click.ClickException:
    return _refuse(source, f"it is over the {max_bytes // 1024} KB limit.")


def _read_file(source: str, *, max_bytes: int = MAX_LOGO_BYTES) -> bytes:
    path = Path(source).expanduser()
    if not path.is_file():
        raise _refuse(source, "it is not a file.")
    try:
        if path.stat().st_size > max_bytes:
            raise _too_big(source, max_bytes)
        with path.open("rb") as f:
            data = f.read(max_bytes + 1)
    except OSError as e:
        raise _refuse(
            source, f"it cannot be read ({e.strerror or type(e).__name__})."
        ) from e
    if len(data) > max_bytes:
        raise _too_big(source, max_bytes)
    return data


def _check_url(source: str, url: str, *, http_ok: bool) -> None:
    parsed = urlparse(url)
    if not parsed.hostname or not (
        parsed.scheme == "https" or (parsed.scheme == "http" and http_ok)
    ):
        raise _refuse(source, "a URL must be https (http only for localhost).")


def _download(source: str) -> bytes:
    # Imported here to keep requests off the CLI's cold start.
    import requests

    # A remote https source can't send us to plain http on this machine.
    http_ok = urlparse(source).hostname in _LOCAL_HOSTS
    _check_url(source, source, http_ok=http_ok)
    deadline = time.monotonic() + _DOWNLOAD_SECONDS
    url = source
    try:
        # Redirects are followed by hand: each target is checked before it is requested.
        for _ in range(_MAX_REDIRECTS + 1):
            response = requests.get(
                url, stream=True, timeout=_DOWNLOAD_TIMEOUT, allow_redirects=False
            )
            try:
                location = response.headers.get("Location")
                if response.status_code in _REDIRECTS and location:
                    url = urljoin(url, location)
                    _check_url(source, url, http_ok=http_ok)
                    continue
                response.raise_for_status()
                if int(response.headers.get("Content-Length") or 0) > MAX_LOGO_BYTES:
                    raise _too_big(source)
                data = b""
                for chunk in response.iter_content(chunk_size=16 * 1024):
                    if time.monotonic() > deadline:
                        raise _refuse(source, "the download took too long.")
                    data += chunk
                    if len(data) > MAX_LOGO_BYTES:
                        raise _too_big(source)
                return data
            finally:
                response.close()
        raise _refuse(source, "it redirects too many times.")
    except (requests.RequestException, ValueError) as e:
        raise _refuse(source, f"could not download it ({type(e).__name__}).") from e


def _content_type(source: str, data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<"):
        _check_svg(source, data)
        return "image/svg+xml"
    raise _refuse(source, f"it is not {_KINDS}.")


def _check_svg(source: str, data: bytes) -> None:
    """An SVG is XML: refuse a DOCTYPE (entity tricks) and anything whose root is not <svg>."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise _refuse(source, "an SVG must be UTF-8.") from e
    if "<!doctype" in text.lower() or "<!entity" in text.lower():
        raise _refuse(source, "an SVG with a DOCTYPE is not accepted.")
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, ValueError) as e:
        raise _refuse(source, "it is not valid SVG.") from e
    if root.tag != _SVG_NAMESPACE:
        raise _refuse(source, f"it is not an SVG, {_KINDS} is needed.")


def _check_css_urls(source: str, text: str) -> None:
    for match in _CSS_URL_RE.finditer(text):
        target = match.group(2).strip()
        if target and not target.startswith("#"):
            raise _refuse(
                source, "extension SVG CSS url() may only reference local fragments."
            )


def _check_static_svg_elements(source: str, data: bytes) -> None:
    """Reject active script/animation/link/external-url elements inside extension SVGs."""
    root = ET.fromstring(data)
    for elem in root.iter():
        local_tag = elem.tag.rsplit("}", 1)[-1].lower()
        if local_tag in _SVG_FORBIDDEN_TAGS:
            raise _refuse(source, f"extension SVG may not contain <{local_tag}>.")
        if local_tag == "style" and elem.text:
            if "@import" in elem.text.lower():
                raise _refuse(source, "extension SVG style may not use @import.")
            _check_css_urls(source, elem.text)
        for attr, val in elem.attrib.items():
            local_attr = attr.rsplit("}", 1)[-1].lower()
            if local_attr.startswith("on"):
                raise _refuse(
                    source, f"extension SVG may not contain event attribute {local_attr}."
                )
            if "javascript:" in val.lower():
                raise _refuse(source, "extension SVG may not contain javascript: URIs.")
            if (
                (local_attr == "href" or attr.lower().endswith(":href"))
                and val.strip()
                and not val.strip().startswith("#")
            ):
                raise _refuse(
                    source, "extension SVG href may only reference local fragments."
                )
            _check_css_urls(source, val)


def _has_symlink_ancestor(candidate: Path, stop_at: Path) -> bool:
    current = candidate
    while True:
        if current.is_symlink():
            return True
        if current == stop_at:
            return False
        parent = current.parent
        if parent == current:
            return False
        current = parent


def _load_validated_image(
    ext_dir: Path, resolved_root: Path, rel: str, *, max_bytes: int
) -> Logo:
    candidate = ext_dir / rel
    if _has_symlink_ancestor(candidate, ext_dir):
        raise _refuse(
            str(candidate), "symlinks are not permitted in extension UI assets."
        )
    if not candidate.is_file():
        raise _refuse(str(candidate), "asset is missing.")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(resolved_root):
        raise _refuse(str(candidate), "asset escapes extension root.")
    data = _read_file(str(resolved), max_bytes=max_bytes)
    ctype = _content_type(str(resolved), data)
    if ctype == "image/svg+xml":
        _check_static_svg_elements(str(resolved), data)
    return Logo(data, ctype)


def parse_extension_logo_path(path: str) -> str | None:
    """Return the validated extension slug for `/brand/extensions/<name>/logo`, else None."""
    match = _EXT_LOGO_PATH_RE.fullmatch(path)
    return match.group(1) if match else None


def parse_extension_icon_path(path: str) -> tuple[str, str, bool] | None:
    """Parse `/brand/extensions/<ext>/icons/<id>(-dark)?` into `(ext, icon_id, is_dark)`."""
    match = _EXT_ICON_PATH_RE.fullmatch(path)
    if match is None:
        return None
    ext_name, icon_id, dark_suffix = match.group(1), match.group(2), match.group(3)
    if not _ICON_ID_RE.fullmatch(icon_id) or icon_id.endswith("-dark"):
        return None
    return ext_name, icon_id, bool(dark_suffix)


def extension_logo_url(name: str, logo: Logo) -> str:
    """Cache-busted same-origin URL for an extension's validated logo asset."""
    return f"{EXTENSION_LOGO_PREFIX}{name}/logo?v={logo.digest}"


def extension_icon_url(
    name: str, icon_id: str, icon: Logo, dark: Logo | None = None
) -> str:
    """Cache-busted same-origin URL for an extension icon, with optional dark-mode digest."""
    base = f"{EXTENSION_LOGO_PREFIX}{name}/icons/{icon_id}?v={icon.digest}"
    if dark is not None:
        return f"{base}&dark={dark.digest}"
    return base


def load_extension_logo(ext_dir: Path) -> Logo | None:
    """Load and validate an extension's bundled `ui/logo.svg` or `ui/logo.png`, or None."""
    try:
        resolved_root = ext_dir.resolve()
    except OSError:
        return None
    if not resolved_root.is_dir():
        return None
    for rel in _EXTENSION_LOGO_CANDIDATES:
        candidate = ext_dir / rel
        if not candidate.exists() and not candidate.is_symlink():
            continue
        try:
            return _load_validated_image(
                ext_dir, resolved_root, rel, max_bytes=MAX_LOGO_BYTES
            )
        except (click.ClickException, OSError, ET.ParseError, ValueError):
            continue
    return None


def load_extension_icon(
    ext_dir: Path, icon_id: str, *, dark: bool = False
) -> Logo | None:
    """Load and validate an extension's `ui/icons/<id>(-dark)?.{svg,png,webp}`, or None."""
    if not _ICON_ID_RE.fullmatch(icon_id) or icon_id.endswith("-dark"):
        return None
    try:
        resolved_root = ext_dir.resolve()
    except OSError:
        return None
    if not resolved_root.is_dir():
        return None
    stem = f"{icon_id}-dark" if dark else icon_id
    for ext in _EXTENSION_ICON_EXTS:
        rel = f"ui/icons/{stem}{ext}"
        candidate = ext_dir / rel
        if not candidate.exists() and not candidate.is_symlink():
            continue
        try:
            return _load_validated_image(
                ext_dir, resolved_root, rel, max_bytes=MAX_ICON_BYTES
            )
        except (click.ClickException, OSError, ET.ParseError, ValueError):
            continue
    return None


def resolve_extension_logo(
    name: str,
    user_config_dir: Path,
    project_dir: Path | None = None,
    *,
    allow_project: bool = True,
) -> Logo | None:
    """Locate and validate an installed extension's logo across user and optional project scopes."""
    if not _EXT_NAME_RE.fullmatch(name):
        return None
    candidates = [user_config_dir / "extensions" / name]
    if allow_project and project_dir is not None:
        candidates.append(project_dir / ".agents" / "extensions" / name)
    for ext_dir in candidates:
        logo = load_extension_logo(ext_dir)
        if logo is not None:
            return logo
    return None


def resolve_extension_icon(
    name: str,
    icon_id: str,
    user_config_dir: Path,
    project_dir: Path | None = None,
    *,
    dark: bool = False,
    allow_project: bool = True,
) -> Logo | None:
    """Locate and validate an installed extension's custom icon across allowed scopes."""
    if not _EXT_NAME_RE.fullmatch(name):
        return None
    candidates = [user_config_dir / "extensions" / name]
    if allow_project and project_dir is not None:
        candidates.append(project_dir / ".agents" / "extensions" / name)
    for ext_dir in candidates:
        icon = load_extension_icon(ext_dir, icon_id, dark=dark)
        if icon is not None:
            return icon
    return None


def resolve_content_icon(
    raw_icon: Any,
    ext_name: str,
    ext_root: Path | None,
    notes: list[str],
    context: str,
) -> str | None:
    """Resolve an icon declaration (`symbol:<name>` or `<icon-id>`) into its wire value."""
    if not isinstance(raw_icon, str) or not raw_icon:
        notes.append(f"{context}: icon must be a non-empty string.")
        return None
    if raw_icon.startswith("symbol:"):
        symbol_name = raw_icon[len("symbol:") :]
        if not is_material_symbol(symbol_name):
            notes.append(
                f"{context}: icon {raw_icon!r} has invalid Material Symbol name."
            )
            return None
        return raw_icon
    if not _ICON_ID_RE.fullmatch(raw_icon) or raw_icon.endswith("-dark"):
        notes.append(
            f"{context}: icon {raw_icon!r} must be a valid icon id or 'symbol:<name>'."
        )
        return None
    if not _EXT_NAME_RE.fullmatch(ext_name) or ext_root is None:
        notes.append(f"{context}: icon {raw_icon!r} could not be resolved.")
        return None
    icon = load_extension_icon(ext_root, raw_icon, dark=False)
    if icon is None:
        notes.append(
            f"{context}: icon {raw_icon!r} not found or invalid under ui/icons/."
        )
        return None
    dark_icon = load_extension_icon(ext_root, raw_icon, dark=True)
    return extension_icon_url(ext_name, raw_icon, icon, dark=dark_icon)


def validate_extension_ui_assets(
    extension_root: Path,
) -> tuple[str, list[str], list[str]] | None:
    """Validate optional `ui/` assets (`logo.*`, `about.md`, `icons/*`) for `extension check`.

    Returns `None` when the extension declares no `ui/` directory.
    """
    ui_dir = extension_root / "ui"
    if not ui_dir.exists() and not ui_dir.is_symlink():
        return None
    errors: list[str] = []
    warnings: list[str] = []
    try:
        resolved_root = extension_root.resolve()
    except OSError as e:
        return "invalid extension root", [f"Could not resolve extension root: {e}"], []

    if ui_dir.is_symlink() or not ui_dir.is_dir():
        return (
            "invalid ui/ directory",
            ["ui/ must be a regular directory (not a symlink or file)."],
            [],
        )

    checked = 0
    for rel in _EXTENSION_LOGO_CANDIDATES:
        candidate = extension_root / rel
        if not candidate.exists() and not candidate.is_symlink():
            continue
        checked += 1
        try:
            _load_validated_image(
                extension_root, resolved_root, rel, max_bytes=MAX_LOGO_BYTES
            )
        except (click.ClickException, OSError, ET.ParseError, ValueError) as e:
            errors.append(f"{rel}: {e}")

    about_path = ui_dir / "about.md"
    if about_path.exists() or about_path.is_symlink():
        checked += 1
        if _has_symlink_ancestor(about_path, extension_root):
            errors.append("ui/about.md: symlinks are not permitted.")
        elif not about_path.is_file():
            errors.append("ui/about.md: must be a regular file.")
        elif load_extension_about(extension_root) is None:
            errors.append(
                f"ui/about.md: must be non-empty UTF-8 at most {MAX_ABOUT_BYTES} bytes."
            )

    icons_dir = ui_dir / "icons"
    if icons_dir.exists() or icons_dir.is_symlink():
        if icons_dir.is_symlink() or not icons_dir.is_dir():
            errors.append(
                "ui/icons/: must be a regular directory (not a symlink or file)."
            )
        else:
            seen_variants: dict[tuple[str, bool], str] = {}
            light_ids: set[str] = set()
            dark_ids: set[str] = set()
            for entry in sorted(icons_dir.iterdir(), key=lambda p: p.name):
                if entry.name in _ICON_LICENSE_NAMES:
                    if (
                        _has_symlink_ancestor(entry, extension_root)
                        or not entry.is_file()
                    ):
                        errors.append(
                            f"ui/icons/{entry.name}: must be a regular non-symlink file."
                        )
                    continue
                if _has_symlink_ancestor(entry, extension_root):
                    errors.append(f"ui/icons/{entry.name}: symlinks are not permitted.")
                    continue
                if not entry.is_file():
                    errors.append(
                        f"ui/icons/{entry.name}: subdirectories or special files are not allowed."
                    )
                    continue
                suffix = entry.suffix.lower()
                if suffix not in _EXTENSION_ICON_EXTS:
                    errors.append(
                        f"ui/icons/{entry.name}: unsupported extension (expected .svg, .png, or .webp)."
                    )
                    continue
                stem = entry.stem
                if stem.endswith("-dark"):
                    icon_id = stem[:-5]
                    is_dark = True
                else:
                    icon_id = stem
                    is_dark = False
                if not _ICON_ID_RE.fullmatch(icon_id) or icon_id.endswith("-dark"):
                    errors.append(
                        f"ui/icons/{entry.name}: icon id {icon_id!r} must match [a-z0-9][a-z0-9_-]* and not end with '-dark'."
                    )
                    continue
                variant_key = (icon_id, is_dark)
                if variant_key in seen_variants:
                    errors.append(
                        f"ui/icons/{entry.name}: duplicate icon format for {stem!r} (already have {seen_variants[variant_key]})."
                    )
                seen_variants[variant_key] = entry.name
                if is_dark:
                    dark_ids.add(icon_id)
                else:
                    light_ids.add(icon_id)
                checked += 1
                try:
                    _load_validated_image(
                        extension_root,
                        resolved_root,
                        f"ui/icons/{entry.name}",
                        max_bytes=MAX_ICON_BYTES,
                    )
                except (click.ClickException, OSError, ET.ParseError, ValueError) as e:
                    errors.append(f"ui/icons/{entry.name}: {e}")
            for orphan in sorted(dark_ids - light_ids):
                errors.append(
                    f"ui/icons/: dark variant '{orphan}-dark' has no base '{orphan}' icon."
                )
            if len(light_ids) > MAX_EXTENSION_ICONS:
                errors.append(
                    f"ui/icons/: found {len(light_ids)} icons, which exceeds the {MAX_EXTENSION_ICONS}-icon limit."
                )

    if errors:
        return f"{len(errors)} UI asset error(s)", errors, warnings
    return f"{checked} UI asset(s) validated", [], warnings


MAX_ABOUT_BYTES = 4096


def load_extension_about(ext_dir: Path) -> str | None:
    """Load an extension's optional `ui/about.md` text (UTF-8, symlink-free, <= 4 KB)."""
    try:
        resolved_root = ext_dir.resolve()
    except OSError:
        return None
    if not resolved_root.is_dir():
        return None
    candidate = ext_dir / "ui" / "about.md"
    if candidate.is_symlink() or candidate.parent.is_symlink():
        return None
    if not candidate.is_file():
        return None
    try:
        resolved = candidate.resolve()
        if not resolved.is_relative_to(resolved_root):
            return None
        raw = resolved.read_bytes()
    except OSError:
        return None
    if not raw or len(raw) > MAX_ABOUT_BYTES:
        return None
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    return text or None
