from __future__ import annotations

import json
import re
import zlib
from urllib.parse import parse_qs, unquote, urlparse
from xml.etree import ElementTree

from app.services.integration.danmu.models import DanmuColorStyle, DanmuComment


_XML_NUMERIC_REFERENCES = re.compile(
    rb"<!\[CDATA\[.*?\]\]>|<!--.*?-->|<\?.*?\?>|&#(x[0-9A-Fa-f]+|[0-9]+);",
    re.DOTALL,
)


def vendor_text(value: str | None) -> str:
    return (value or "").strip().lower()


def parse_query_from_deeplink(url: str) -> dict[str, list[str]]:
    parsed = urlparse(url or "")
    query_mapping: dict[str, list[str]] = parse_qs(parsed.query)
    path_values = query_mapping.get("path") or []
    if path_values:
        path = unquote(path_values[0])
        if "?" in path:
            nested_query = parse_qs(path.split("?", 1)[1])
            query_mapping.update(nested_query)
    return query_mapping


def first_query_value(query: dict[str, list[str]], key: str) -> str | None:
    query_mapping: dict[str, list[str]] = query
    values = query_mapping.get(key) or []
    return values[0] if values else None


def parse_hex_color(value: str | None) -> str | None:
    color = (value or "").strip().removeprefix("#")
    return color.lower() if re.fullmatch(r"[0-9a-fA-F]{6}", color) else None


def parse_decimal_color(value: str | None) -> str | None:
    if not value or not re.fullmatch(r"[0-9]{1,8}", value):
        return None
    color = int(value)
    return f"{color:06x}" if 0 <= color <= 0xFFFFFF else None


def parse_bilibili_xml(payload: bytes) -> list[DanmuComment]:
    root = ElementTree.fromstring(payload)
    comments: list[DanmuComment] = []
    for node in root.findall(".//d"):
        text = (node.text or "").strip()
        if not text:
            continue
        attrs_mapping: dict[str, str] = node.attrib
        attrs = (attrs_mapping.get("p") or "").split(",")
        try:
            time_seconds = float(attrs[0])
        except (IndexError, TypeError, ValueError):
            time_seconds = 0.0
        color = parse_decimal_color(attrs[3]) if len(attrs) > 3 else None
        comments.append(DanmuComment(time_seconds=time_seconds, text=text, color=color or "ffffff"))
    return comments


def parse_iqiyi_xml(payload: bytes) -> list[DanmuComment]:
    try:
        xml_payload = zlib.decompress(payload)
    except zlib.error:
        xml_payload = payload
    try:
        root = ElementTree.fromstring(xml_payload)
    except ElementTree.ParseError:
        # The upstream feed can contain numeric references forbidden by XML 1.0.
        cleaned = _XML_NUMERIC_REFERENCES.sub(_valid_xml_character_reference, xml_payload)
        if cleaned == xml_payload:
            raise
        root = ElementTree.fromstring(cleaned)
    comments: list[DanmuComment] = []
    for node in root.findall(".//bulletInfo"):
        text = (node.findtext("content") or "").strip()
        if not text:
            continue
        try:
            time_seconds = float(node.findtext("showTime") or 0)
        except (TypeError, ValueError):
            time_seconds = 0.0
        color = parse_hex_color(node.findtext("color"))
        comments.append(DanmuComment(time_seconds=time_seconds, text=text, color=color or "ffffff"))
    return comments


def _valid_xml_character_reference(match: re.Match[bytes]) -> bytes:
    reference = match[1]
    if reference is None:
        return match[0]
    hexadecimal = reference.startswith(b"x")
    digits = reference[1:] if hexadecimal else reference
    digits = digits.lstrip(b"0") or b"0"
    if len(digits) > (6 if hexadecimal else 7):
        return b""
    codepoint = int(digits, 16 if hexadecimal else 10)
    if codepoint in (9, 10, 13) or 32 <= codepoint <= 0xD7FF or 0xE000 <= codepoint <= 0xFFFD or 0x10000 <= codepoint <= 0x10FFFF:
        return match[0]
    return b""


def parse_qq_json(payload: bytes, *, offset_seconds: float = 0.0) -> list[DanmuComment]:
    data_mapping: dict = json.loads(payload.decode("utf-8"))
    comments: list[DanmuComment] = []
    for item in data_mapping.get("barrage_list") or []:
        if type(item) is not dict:
            continue
        item_mapping: dict = item
        text = str(item_mapping.get("content") or "").strip()
        if not text:
            continue
        try:
            time_seconds = float(item_mapping.get("time_offset") or 0) / 1000 + offset_seconds
        except (TypeError, ValueError):
            time_seconds = 0.0
        style = DanmuColorStyle.from_payload(item_mapping.get("content_style"))
        gradient_color = parse_hex_color(style.gradient_colors[0]) if style.gradient_colors else None
        color = gradient_color or parse_hex_color(style.color)
        comments.append(DanmuComment(time_seconds=time_seconds, text=text, color=color or "ffffff"))
    return comments


def parse_mgtv_json(payload: bytes) -> tuple[list[DanmuComment], int | None]:
    data_mapping: dict = json.loads(payload.decode("utf-8"))
    inner_value = data_mapping.get("data")
    if type(inner_value) is not dict:
        return [], None
    inner_mapping: dict = inner_value
    comments: list[DanmuComment] = []
    for item in inner_mapping.get("items") or []:
        if type(item) is not dict:
            continue
        item_mapping: dict = item
        text = str(item_mapping.get("content") or "").strip()
        if not text:
            continue
        try:
            time_seconds = float(item_mapping.get("time") or 0) / 1000.0
        except (TypeError, ValueError):
            time_seconds = 0.0
        color = _parse_mgtv_color(item_mapping.get("v2_color"), item_mapping.get("color"))
        pos = item_mapping.get("v2_position")
        mode = "top" if pos == 1 else "bottom" if pos == 2 else "scroll"
        comments.append(DanmuComment(time_seconds=time_seconds, text=text, mode=mode, color=color or "ffffff"))
    next_raw = inner_mapping.get("next")
    try:
        next_ms = int(next_raw) if next_raw is not None else None
    except (TypeError, ValueError):
        next_ms = None
    return comments, next_ms


def _parse_mgtv_color(v2_color_value, fallback_color) -> str | None:
    if type(v2_color_value) is dict:
        v2_color_mapping: dict = v2_color_value
        left_value = v2_color_mapping.get("color_left")
        if type(left_value) is dict:
            left_mapping: dict = left_value
            try:
                r = int(left_mapping["r"])
                g = int(left_mapping["g"])
                b = int(left_mapping["b"])
                if 0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255:
                    return f"{r:02x}{g:02x}{b:02x}"
            except (KeyError, TypeError, ValueError):
                pass
    return parse_hex_color(str(fallback_color or ""))


def extract_youku_video_id(url: str) -> str | None:
    match = re.search(r"/v_show/id_([^./?#]+)", url or "")
    return match.group(1) if match else None


def extract_youku_show_id(url: str) -> str | None:
    match = re.search(r"/v_nextstage/id_([^./?#]+)", url or "")
    if match:
        return match.group(1)
    query = parse_query_from_deeplink(url)
    return first_query_value(query, "showId") or first_query_value(query, "show_id")
