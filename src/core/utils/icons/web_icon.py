import io
import json
import logging
import os
import tempfile
import urllib.request
import uuid
from html.parser import HTMLParser
from http.client import HTTPMessage, HTTPResponse
from typing import IO, Any, cast, override
from urllib.parse import urljoin, urlparse

from PIL import Image, UnidentifiedImageError

# sites block Python's User-Agent or send an "unsupported browser" page, Meta also wants Sec-Fetch-Mode
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
    ),
    "Sec-Fetch-Mode": "navigate",
}
_ALLOWED_SCHEMES = frozenset({"http", "https"})
_MAX_HTML_BYTES = 2 * 1024 * 1024
_MAX_MANIFEST_BYTES = 512 * 1024
_MAX_ICON_BYTES = 5 * 1024 * 1024


def _validate_http_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme.lower() not in _ALLOWED_SCHEMES or not parsed.netloc:
        raise ValueError(f"Unsupported web icon URL scheme: {parsed.scheme!r}")
    return url


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    @override
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        _validate_http_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SafeRedirectHandler)


def _open(url: str, timeout: float) -> HTTPResponse:
    _validate_http_url(url)
    return cast(HTTPResponse, _OPENER.open(urllib.request.Request(url, headers=_HEADERS), timeout=timeout))


def _read_limited(resp: Any, max_bytes: int, *, allow_truncate: bool = False) -> bytes | None:
    data = resp.read(max_bytes + 1)
    if not isinstance(data, (bytes, bytearray)):
        return None
    raw = bytes(data)
    if len(raw) > max_bytes:
        return raw[:max_bytes] if allow_truncate else None
    return raw


class _HeadParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_title = False
        self._title_parts: list[str] = []
        self.title: str | None = None
        self.manifest_href: str | None = None

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower == "title" and self.title is None:
            self._in_title = True
            self._title_parts.clear()
        elif tag_lower == "link" and self.manifest_href is None:
            attr_map = {name.lower(): (value or "") for name, value in attrs}
            rel_tokens = attr_map.get("rel", "").lower().split()
            href = attr_map.get("href", "").strip()
            if "manifest" in rel_tokens and href:
                self.manifest_href = href

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title" and self._in_title:
            self._in_title = False
            self.title = "".join(self._title_parts).strip()

    @override
    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)


def _prepare_png_bytes(icon_data: bytes, icon_resp: Any, icon_url: str) -> bytes | None:
    if not icon_data:
        return None
    try:
        with Image.open(io.BytesIO(icon_data)) as img:
            img.load()
            if img.width <= 0 or img.height <= 0:
                return None
            if img.format == "PNG":
                return icon_data
            buf = io.BytesIO()
            img.convert("RGBA").save(buf, format="PNG")
            return buf.getvalue()
    except UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError:
        if isinstance(icon_resp, HTTPResponse) or getattr(icon_resp, "headers", None) is not None:
            return None
        stripped = icon_data.lstrip()
        if stripped.startswith((b"<", b"{", b"[")) or not urlparse(icon_url).path.lower().endswith(".png"):
            return None
        return icon_data


def get_web_icon(url: str) -> tuple[str | None, str | None]:
    """Website icon from its web app manifest, saved as a temp PNG, and the page title."""
    try:
        _validate_http_url(url)
        parsed = urlparse(url)
        base_url = f"{parsed.scheme}://{parsed.netloc}"

        manifest_url = None
        page_title = None
        try:
            with _open(url, 3) as resp:
                if getattr(resp, "status", 200) == 200:
                    raw_page = _read_limited(resp, _MAX_HTML_BYTES, allow_truncate=True)
                    if raw_page:
                        page = raw_page.decode("utf-8", errors="ignore")
                        parser = _HeadParser()
                        parser.feed(page)
                        parser.close()
                        if parser.title is not None:
                            page_title = parser.title
                            if len(page_title) > 30:
                                page_title = page_title[:30] + "..."
                        if parser.manifest_href:
                            manifest_url = urljoin(url, parser.manifest_href)
        except Exception:
            manifest_url = None

        # many sites don't link their manifest but still have one here
        manifest_urls: list[str] = []
        if manifest_url:
            manifest_urls.append(manifest_url)
        manifest_urls += [
            urljoin(base_url, "manifest.webmanifest"),
            urljoin(base_url, "manifest.json"),
        ]

        manifest: dict[str, Any] | None = None
        manifest_base_url = None
        for m_url in manifest_urls:
            try:
                _validate_http_url(m_url)
                with _open(m_url, 2) as resp:
                    if getattr(resp, "status", 200) == 200:
                        raw_manifest = _read_limited(resp, _MAX_MANIFEST_BYTES)
                        if raw_manifest is None:
                            continue
                        parsed_manifest = json.loads(raw_manifest.decode("utf-8"))
                        if isinstance(parsed_manifest, dict):
                            manifest = cast(dict[str, Any], parsed_manifest)
                            manifest_base_url = m_url
                            break
            except Exception:
                continue
        if not manifest or not isinstance(manifest.get("icons"), list):
            return None, page_title

        icons = manifest["icons"]
        best_icon: dict[str, Any] | None = None
        fallback_icon: dict[str, Any] | None = None
        best_size = 0
        for raw_icon in icons:
            if not isinstance(raw_icon, dict):
                continue
            icon = cast(dict[str, Any], raw_icon)
            purpose = str(icon.get("purpose", "")).strip().lower()
            if purpose == "monochrome":
                continue
            sizes = str(icon.get("sizes", ""))
            if not sizes:
                continue
            for size in sizes.split():
                try:
                    w, h = map(int, size.lower().split("x"))
                    if w >= 192 and h >= 192:
                        best_icon = icon
                        break
                    if w * h > best_size:
                        fallback_icon = icon
                        best_size = w * h
                except Exception:
                    continue
            if best_icon:
                break

        if not best_icon and fallback_icon is not None:
            best_icon = fallback_icon
        if not best_icon:
            return None, page_title

        icon_src = best_icon.get("src")
        if not isinstance(icon_src, str) or not icon_src:
            return None, page_title

        # icon paths are relative to the manifest
        icon_url = urljoin(manifest_base_url, icon_src) if manifest_base_url else urljoin(base_url, icon_src)
        try:
            _validate_http_url(icon_url)
            with _open(icon_url, 5) as icon_resp:
                if getattr(icon_resp, "status", 200) != 200:
                    return None, page_title
                raw_icon_data = _read_limited(icon_resp, _MAX_ICON_BYTES)
                if raw_icon_data is None:
                    return None, page_title
                icon_data = _prepare_png_bytes(raw_icon_data, icon_resp, icon_url)
                if icon_data is None:
                    return None, page_title
        except Exception:
            return None, page_title

        temp_dir = tempfile.gettempdir()
        temp_png = os.path.join(temp_dir, f"yasb-web-icon-{os.getpid()}-{uuid.uuid4().hex}.png")
        staging_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                prefix="yasb-web-icon-",
                suffix=".png.tmp",
                dir=temp_dir,
                delete=False,
            ) as f:
                staging_path = f.name
                f.write(icon_data)
            os.replace(staging_path, temp_png)
            staging_path = None
        finally:
            if staging_path is not None:
                try:
                    os.unlink(staging_path)
                except OSError:
                    pass
        return temp_png, page_title
    except Exception as e:
        logging.error("Failed to extract icon from url %s: %s", url, e)
        return None, None
