"""Manage optional downloadable / imported UI font packs under ADMIN_DATA/fonts."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urljoin

import requests

from .. import _paths
from . import network_proxy
from .self_update import atomic_json
from .update_lock import FileMutex

log = logging.getLogger(__name__)

PACK_ID_RE = re.compile(r"^[a-z0-9-]+$")
FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.(?:woff2|ttf|otf)$")
ALLOWED_LOCAL_EXTS = {".woff2", ".ttf", ".otf"}
MAX_LOCAL_FONT_BYTES = 40 * 1024 * 1024
FONT_MAGIC_HEADERS = (b"wOF2", b"\x00\x01\x00\x00", b"OTTO", b"ttcf")
BOLD_STYLES = {"restrained", "standard"}

BODY_WEIGHT_MIN = 300
BODY_WEIGHT_MAX = 550
BODY_WEIGHT_DEFAULT = 400
BOLD_WEIGHT_MIN = 480
BOLD_WEIGHT_MAX = 750
DEFAULT_BOLD_WEIGHT_BY_STYLE = {"restrained": 600, "standard": 700}
FONT_ROLES = {"cjk", "latin", "mono"}

LATIN_ASSET_PACKS: dict[str, tuple[dict[str, Any], ...]] = {
    "inter": (
        {
            "family": "GA Latin Sans",
            "file": "inter-latin-wght-normal.woff2",
            "weight": "100 900",
            "style": "normal",
            "unicodeRange": "U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+0304, U+0308, U+0329, U+2000-206F, U+20AC, U+2122, U+2191, U+2193, U+2212, U+FEFF, U+FFFD",
            "size": 48256,
            "sha256": "3100e775e8616cd2611beecfa23a4263d7037586789b43f035236a2e6fbd4c62",
            "urls": (
                "https://cdn.npmmirror.com/packages/@fontsource-variable/inter/5.3.0/files/files/inter-latin-wght-normal.woff2",
                "https://cdn.jsdelivr.net/npm/@fontsource-variable/inter@5.3.0/files/inter-latin-wght-normal.woff2",
            ),
        },
        {
            "family": "GA Latin Sans",
            "file": "inter-latin-wght-italic.woff2",
            "weight": "100 900",
            "style": "italic",
            "unicodeRange": "U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+0304, U+0308, U+0329, U+2000-206F, U+20AC, U+2122, U+2191, U+2193, U+2212, U+FEFF, U+FFFD",
            "size": 51832,
            "sha256": "7291b5970da2237441273c03b424a504b70b18f09791473fab99687dcc314720",
            "urls": (
                "https://cdn.npmmirror.com/packages/@fontsource-variable/inter/5.3.0/files/files/inter-latin-wght-italic.woff2",
                "https://cdn.jsdelivr.net/npm/@fontsource-variable/inter@5.3.0/files/inter-latin-wght-italic.woff2",
            ),
        },
    ),
    "geist": (
        {
            "family": "GA Latin Sans",
            "file": "geist-latin-wght-normal.woff2",
            "weight": "100 900",
            "style": "normal",
            "unicodeRange": "U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+0304, U+0308, U+0329, U+2000-206F, U+20AC, U+2122, U+2191, U+2193, U+2212, U+2215, U+FEFF, U+FFFD",
            "size": 29400,
            "sha256": "19f9c92546aa300c312235e3125af1b81394d8db9a4bc4a425cd5b641d2d54e1",
            "urls": (
                "https://cdn.npmmirror.com/packages/@fontsource-variable/geist/5.3.0/files/files/geist-latin-wght-normal.woff2",
                "https://cdn.jsdelivr.net/npm/@fontsource-variable/geist@5.3.0/files/geist-latin-wght-normal.woff2",
            ),
        },
        {
            "family": "GA Latin Sans",
            "file": "geist-latin-wght-italic.woff2",
            "weight": "100 900",
            "style": "italic",
            "unicodeRange": "U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+0304, U+0308, U+0329, U+2000-206F, U+20AC, U+2122, U+2191, U+2193, U+2212, U+2215, U+FEFF, U+FFFD",
            "size": 31008,
            "sha256": "9b10496762af92659f3b05d2b084b0c8f962c3ecdf637aa764e3b7fd17f5acaf",
            "urls": (
                "https://cdn.npmmirror.com/packages/@fontsource-variable/geist/5.3.0/files/files/geist-latin-wght-italic.woff2",
                "https://cdn.jsdelivr.net/npm/@fontsource-variable/geist@5.3.0/files/geist-latin-wght-italic.woff2",
            ),
        },
    ),
    "plus-jakarta-sans": (
        {
            "family": "GA Latin Sans",
            "file": "plus-jakarta-sans-latin-wght-normal.woff2",
            "weight": "200 800",
            "style": "normal",
            "unicodeRange": "U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+0304, U+0308, U+0329, U+2000-206F, U+20AC, U+2122, U+2191, U+2193, U+2212, U+2215, U+FEFF, U+FFFD",
            "size": 27348,
            "sha256": "153fc85b70298beeb1d61a5f723331649e7f23bb77302a66e61cb3e2fbdb5e79",
            "urls": (
                "https://cdn.npmmirror.com/packages/@fontsource-variable/plus-jakarta-sans/5.3.0/files/files/plus-jakarta-sans-latin-wght-normal.woff2",
                "https://cdn.jsdelivr.net/npm/@fontsource-variable/plus-jakarta-sans@5.3.0/files/plus-jakarta-sans-latin-wght-normal.woff2",
            ),
        },
        {
            "family": "GA Latin Sans",
            "file": "plus-jakarta-sans-latin-wght-italic.woff2",
            "weight": "200 800",
            "style": "italic",
            "unicodeRange": "U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+0304, U+0308, U+0329, U+2000-206F, U+20AC, U+2122, U+2191, U+2193, U+2212, U+2215, U+FEFF, U+FFFD",
            "size": 29600,
            "sha256": "bb113d8f5be89636a9a31ffa0966762126546b98be171d6fa81115abb2cd5352",
            "urls": (
                "https://cdn.npmmirror.com/packages/@fontsource-variable/plus-jakarta-sans/5.3.0/files/files/plus-jakarta-sans-latin-wght-italic.woff2",
                "https://cdn.jsdelivr.net/npm/@fontsource-variable/plus-jakarta-sans@5.3.0/files/plus-jakarta-sans-latin-wght-italic.woff2",
            ),
        },
    ),
    "ibm-plex-sans": (
        {
            "family": "GA Latin Sans",
            "file": "ibm-plex-sans-latin-wght-normal.woff2",
            "weight": "100 700",
            "style": "normal",
            "unicodeRange": "U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+0304, U+0308, U+0329, U+2000-206F, U+20AC, U+2122, U+2191, U+2193, U+2212, U+2215, U+FEFF, U+FFFD",
            "size": 45712,
            "sha256": "e2291e842cf5af167122a22881a740c7f2dda7716f1e8cd76680264f4a859470",
            "urls": (
                "https://cdn.npmmirror.com/packages/@fontsource-variable/ibm-plex-sans/5.3.0/files/files/ibm-plex-sans-latin-wght-normal.woff2",
                "https://cdn.jsdelivr.net/npm/@fontsource-variable/ibm-plex-sans@5.3.0/files/ibm-plex-sans-latin-wght-normal.woff2",
            ),
        },
        {
            "family": "GA Latin Sans",
            "file": "ibm-plex-sans-latin-wght-italic.woff2",
            "weight": "100 700",
            "style": "italic",
            "unicodeRange": "U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+0304, U+0308, U+0329, U+2000-206F, U+20AC, U+2122, U+2191, U+2193, U+2212, U+2215, U+FEFF, U+FFFD",
            "size": 50184,
            "sha256": "4363757d2695c7633f98472855849f7c30528eba869d7968ee35b58c87cf14c1",
            "urls": (
                "https://cdn.npmmirror.com/packages/@fontsource-variable/ibm-plex-sans/5.3.0/files/files/ibm-plex-sans-latin-wght-italic.woff2",
                "https://cdn.jsdelivr.net/npm/@fontsource-variable/ibm-plex-sans@5.3.0/files/ibm-plex-sans-latin-wght-italic.woff2",
            ),
        },
    ),
}

MONO_ASSET_PACKS: dict[str, tuple[dict[str, Any], ...]] = {
    "jetbrains-mono": (
        {
            "family": "GA Mono",
            "file": "jetbrains-mono-latin-wght-normal.woff2",
            "weight": "100 800",
            "style": "normal",
            "size": 40404,
            "sha256": "18be452724bfdc236c074ca94a249a7f41a86752c7d04ab258ce9ed5651f6a7e",
            "urls": (
                "https://cdn.npmmirror.com/packages/@fontsource-variable/jetbrains-mono/5.3.0/files/files/jetbrains-mono-latin-wght-normal.woff2",
                "https://cdn.jsdelivr.net/npm/@fontsource-variable/jetbrains-mono@5.3.0/files/jetbrains-mono-latin-wght-normal.woff2",
            ),
        },
    ),
    "geist-mono": (
        {
            "family": "GA Mono",
            "file": "geist-mono-latin-wght-normal.woff2",
            "weight": "100 900",
            "style": "normal",
            "size": 23128,
            "sha256": "684ad5b531f81d43c1e8c7038262d5db7cdc1f68006e04d6c7769efa8d33c8cc",
            "urls": (
                "https://cdn.npmmirror.com/packages/@fontsource-variable/geist-mono/5.3.0/files/files/geist-mono-latin-wght-normal.woff2",
                "https://cdn.jsdelivr.net/npm/@fontsource-variable/geist-mono@5.3.0/files/geist-mono-latin-wght-normal.woff2",
            ),
        },
    ),
    "fira-code": (
        {
            "family": "GA Mono",
            "file": "fira-code-latin-wght-normal.woff2",
            "weight": "300 700",
            "style": "normal",
            "size": 36276,
            "sha256": "771bf4b79a97fc005d12866168bd39d868a9dd3d5903008fe8b796723c8a56f4",
            "urls": (
                "https://cdn.npmmirror.com/packages/@fontsource-variable/fira-code/5.3.0/files/files/fira-code-latin-wght-normal.woff2",
                "https://cdn.jsdelivr.net/npm/@fontsource-variable/fira-code@5.3.0/files/fira-code-latin-wght-normal.woff2",
            ),
        },
    ),
}

HARMONYOS_ASSETS: tuple[dict[str, Any], ...] = (
    {
        "family": "GA CJK Sans",
        "file": "HarmonyOS_Sans_SC_Regular.woff2",
        "weight": "400",
        "style": "normal",
        "size": 4359364,
        "sha256": "ed837bcd4bc515440e35504c255cdf648fc8611389904b4e44c01fb35b5a0059",
        "urls": (
            "https://cdn.npmmirror.com/packages/@lobehub/webfont-harmony-sans-sc/1.0.0/files/fonts/HarmonyOS_Sans_SC_Regular.woff2",
            "https://cdn.jsdelivr.net/npm/@lobehub/webfont-harmony-sans-sc@1.0.0/fonts/HarmonyOS_Sans_SC_Regular.woff2",
        ),
    },
    {
        "family": "GA CJK Sans",
        "file": "HarmonyOS_Sans_SC_Medium.woff2",
        "weight": "500 600",
        "style": "normal",
        "size": 4440632,
        "sha256": "2402beaeb6813ff143665de9da56e56e3f2b03dc4814bab87ca6e30b9b7f5fac",
        "urls": (
            "https://cdn.npmmirror.com/packages/@lobehub/webfont-harmony-sans-sc/1.0.0/files/fonts/HarmonyOS_Sans_SC_Medium.woff2",
            "https://cdn.jsdelivr.net/npm/@lobehub/webfont-harmony-sans-sc@1.0.0/fonts/HarmonyOS_Sans_SC_Medium.woff2",
        ),
    },
    {
        "family": "GA CJK Sans",
        "file": "HarmonyOS_Sans_SC_Bold.woff2",
        "weight": "700 900",
        "style": "normal",
        "size": 4475560,
        "sha256": "16bb07870bee433a6597e4f13f0e5b08ddffd13ad9d4363364c4c9f84dd6baec",
        "urls": (
            "https://cdn.npmmirror.com/packages/@lobehub/webfont-harmony-sans-sc/1.0.0/files/fonts/HarmonyOS_Sans_SC_Bold.woff2",
            "https://cdn.jsdelivr.net/npm/@lobehub/webfont-harmony-sans-sc@1.0.0/fonts/HarmonyOS_Sans_SC_Bold.woff2",
        ),
    },
)

NOTO_SC_TARBALL = {
    "size": 4648850,
    "sha256": "95a11c5bbacd9995d94fc8cf964ee687307aacf20957ca6a4a16077519388163",
    "urls": (
        "https://registry.npmmirror.com/@fontsource-variable/noto-sans-sc/-/noto-sans-sc-5.3.1.tgz",
        "https://registry.npmjs.org/@fontsource-variable/noto-sans-sc/-/noto-sans-sc-5.3.1.tgz",
    ),
    "css_urls": (
        "https://cdn.npmmirror.com/packages/@fontsource-variable/noto-sans-sc/5.3.1/files/wght.css",
        "https://cdn.jsdelivr.net/npm/@fontsource-variable/noto-sans-sc@5.3.1/wght.css",
    ),
    "files_bases": (
        "https://cdn.npmmirror.com/packages/@fontsource-variable/noto-sans-sc/5.3.1/files/files/",
        "https://cdn.jsdelivr.net/npm/@fontsource-variable/noto-sans-sc@5.3.1/files/",
    ),
}

NOTO_SERIF_SC_TARBALL = {
    "size": 6180193,
    "sha256": "ddadf818338639236bf2b968991856e2dfd788b2bdcb8aa62efe89161eb0a6b9",
    "urls": (
        "https://registry.npmmirror.com/@fontsource-variable/noto-serif-sc/-/noto-serif-sc-5.3.1.tgz",
        "https://registry.npmjs.org/@fontsource-variable/noto-serif-sc/-/noto-serif-sc-5.3.1.tgz",
    ),
    "css_urls": (
        "https://cdn.npmmirror.com/packages/@fontsource-variable/noto-serif-sc/5.3.1/files/wght.css",
        "https://cdn.jsdelivr.net/npm/@fontsource-variable/noto-serif-sc@5.3.1/wght.css",
    ),
    "files_bases": (
        "https://cdn.npmmirror.com/packages/@fontsource-variable/noto-serif-sc/5.3.1/files/files/",
        "https://cdn.jsdelivr.net/npm/@fontsource-variable/noto-serif-sc@5.3.1/files/",
    ),
}

LXGW_WENKAI_SCREEN_TARBALL = {
    "size": 9911496,
    "sha256": "03aef427967833b623f61b7f4057a32f258ac19ea1cd0c2dabfa639b284f93ef",
    "urls": (
        "https://registry.npmmirror.com/cn-fontsource-lxgw-wen-kai-screen/-/cn-fontsource-lxgw-wen-kai-screen-1.0.6.tgz",
        "https://registry.npmjs.org/cn-fontsource-lxgw-wen-kai-screen/-/cn-fontsource-lxgw-wen-kai-screen-1.0.6.tgz",
    ),
    "preview_css_urls": (
        "https://cdn.npmmirror.com/packages/lxgw-wenkai-screen-webfont/1.7.0/files/lxgwwenkaiscreen.css",
        "https://cdn.jsdelivr.net/npm/lxgw-wenkai-screen-webfont@1.7.0/lxgwwenkaiscreen.css",
    ),
    "preview_bases": (
        "https://cdn.npmmirror.com/packages/lxgw-wenkai-screen-webfont/1.7.0/files/files/",
        "https://cdn.jsdelivr.net/npm/lxgw-wenkai-screen-webfont@1.7.0/files/",
    ),
}

MISANS_CSS_VARIANTS: tuple[tuple[str, str], ...] = (
    ("MiSansVF.min.css", "150 700"),
)
MISANS_BASE_URLS = (
    "https://cdn.npmmirror.com/packages/misans/5.0.0/files/lib/Normal/",
    "https://cdn.jsdelivr.net/npm/misans@5.0.0/lib/Normal/",
)


@dataclass(frozen=True)
class FontPackSpec:
    id: str
    role: str  # "cjk" | "latin" | "mono"
    name: str
    summary: str
    license: str
    mode: str  # "latin-enhanced" | "enhanced"
    approx_bytes: int
    variable: bool = False
    weight_range: str = "400"
    category: str = ""


CATALOG: tuple[FontPackSpec, ...] = (
    # ─── 中文字体（CJK） ──────────────────────────────────────
    FontPackSpec(
        id="harmonyos-sans-sc",
        role="cjk",
        name="HarmonyOS Sans SC",
        summary="华为鸿蒙黑体三档字重（Regular / Medium / Bold），字怀收敛耐看，界面阅读稳重统一。",
        license="HarmonyOS Sans License",
        mode="enhanced",
        approx_bytes=13_275_556,
        variable=False,
        weight_range="400 / 500–600 / 700–900",
        category="无衬线 · 多字重",
    ),
    FontPackSpec(
        id="noto-sans-sc",
        role="cjk",
        name="Noto Sans SC 可变体",
        summary="思源黑体 TrueType WOFF2 连续可变体（100–900 全字阶，约 4.6 MB），顺滑适配无级字重调节。",
        license="OFL-1.1",
        mode="enhanced",
        approx_bytes=4_648_850,
        variable=True,
        weight_range="100 900",
        category="无衬线 · 连续可变",
    ),
    FontPackSpec(
        id="misans",
        role="cjk",
        name="MiSans VF 可变体",
        summary="小米 MiSans 可变字重简体切片（150–700 无级字阶，约 4.6 MB），笔画平直现代。",
        license="Apache-2.0",
        mode="enhanced",
        approx_bytes=4_551_884,
        variable=True,
        weight_range="150 700",
        category="无衬线 · 连续可变",
    ),
    FontPackSpec(
        id="noto-serif-sc",
        role="cjk",
        name="Noto Serif SC 可变体",
        summary="思源宋体连续可变体（100–900 全字阶，约 6.2 MB），搭配宣纸纸墨主题长文阅读极具质感。",
        license="OFL-1.1",
        mode="enhanced",
        approx_bytes=6_180_193,
        variable=True,
        weight_range="100 900",
        category="人文衬线 · 连续可变",
    ),
    FontPackSpec(
        id="lxgw-wenkai-screen",
        role="cjk",
        name="霞鹜文楷 Screen",
        summary="专为桌面高分屏校调的霞鹜文楷屏显版（约 9.9 MB），温润舒朗，兼顾长篇总结与笔记阅读。",
        license="OFL-1.1",
        mode="enhanced",
        approx_bytes=9_911_496,
        variable=False,
        weight_range="400",
        category="屏显楷书 · 护眼阅读",
    ),
    # ─── 英文字体（Latin Sans） ────────────────────────────────
    FontPackSpec(
        id="inter",
        role="latin",
        name="Inter 可变体",
        summary="Clean UI sans-serif 0123456789 · 高可读性现代界面西文（100–900 连续可变 · 含斜体，约 100 KB）。",
        license="OFL-1.1",
        mode="latin-enhanced",
        approx_bytes=100_088,
        variable=True,
        weight_range="100 900",
        category="几何平衡 · 连续可变",
    ),
    FontPackSpec(
        id="geist",
        role="latin",
        name="Geist 可变体",
        summary="Modern linear sans 0123456789 · Vercel 利落紧凑无衬线西文（100–900 连续可变 · 含斜体，约 60 KB）。",
        license="OFL-1.1",
        mode="latin-enhanced",
        approx_bytes=60_408,
        variable=True,
        weight_range="100 900",
        category="线性现代 · 连续可变",
    ),
    FontPackSpec(
        id="plus-jakarta-sans",
        role="latin",
        name="Plus Jakarta Sans 可变体",
        summary="Warm geometric sans 0123456789 · 温润几何人文西文（200–800 连续可变 · 含斜体，约 57 KB）。",
        license="OFL-1.1",
        mode="latin-enhanced",
        approx_bytes=56_948,
        variable=True,
        weight_range="200 800",
        category="温润几何 · 连续可变",
    ),
    FontPackSpec(
        id="ibm-plex-sans",
        role="latin",
        name="IBM Plex Sans 可变体",
        summary="Technical doc typography 0123456789 · 理性工整技术西文（100–700 连续可变 · 含斜体，约 96 KB）。",
        license="OFL-1.1",
        mode="latin-enhanced",
        approx_bytes=95_896,
        variable=True,
        weight_range="100 700",
        category="技术人文 · 连续可变",
    ),
    # ─── 代码与等宽数字（Mono） ────────────────────────────────
    FontPackSpec(
        id="jetbrains-mono",
        role="mono",
        name="JetBrains Mono 可变体",
        summary="fn main() -> 0123 != ok · 为长代码与数字对齐设计的等宽字体（100–800 连续可变，仅约 40 KB）。",
        license="OFL-1.1",
        mode="latin-enhanced",
        approx_bytes=40_404,
        variable=True,
        weight_range="100 800",
        category="编程等宽 · 连续可变",
    ),
    FontPackSpec(
        id="geist-mono",
        role="mono",
        name="Geist Mono 可变体",
        summary="const ui = (x: 0123) => x !== 0; · 现代线性等宽字体（100–900 连续可变，仅约 23 KB）。",
        license="OFL-1.1",
        mode="latin-enhanced",
        approx_bytes=23_128,
        variable=True,
        weight_range="100 900",
        category="现代线性 · 连续可变",
    ),
    FontPackSpec(
        id="fira-code",
        role="mono",
        name="Fira Code 可变体",
        summary="let res = a !== b && c >= 0123; · 经典程序员等宽字体（300–700 连续可变，仅约 36 KB）。",
        license="OFL-1.1",
        mode="latin-enhanced",
        approx_bytes=36_276,
        variable=True,
        weight_range="300 700",
        category="经典代码 · 连续可变",
    ),
)
CATALOG_BY_ID = {item.id: item for item in CATALOG}

CSS_FACE_RE = re.compile(r"@font-face\s*\{([^}]+)\}", re.IGNORECASE)
CSS_URL_RE = re.compile(r"url\(['\"]?([^'\")]+\.woff2)['\"]?\)", re.IGNORECASE)
CSS_UNICODE_RE = re.compile(r"unicode-range\s*:\s*([^;}]+)", re.IGNORECASE)


def font_root() -> Path:
    return _paths.ADMIN_DATA / "fonts"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _check_magic(blob: bytes) -> None:
    if len(blob) < 16 or not any(blob.startswith(sig) for sig in FONT_MAGIC_HEADERS):
        raise ValueError("不是有效的 WOFF2/TTF/OTF 字体文件")


def _font_format(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext == ".woff2":
        return "woff2"
    if ext == ".otf":
        return "opentype"
    return "truetype"


def _dir_size(path: Path) -> int:
    total = 0
    try:
        for entry in path.iterdir():
            if entry.is_file():
                total += entry.stat().st_size
    except OSError:
        return 0
    return total


def _download_bytes(urls: tuple[str, ...], *, expected_sha256: str | None = None,
                    on_chunk: Any = None, timeout: tuple[int, int] = (10, 60)) -> bytes:
    last_exc: Exception | None = None
    for url in urls:
        try:
            with network_proxy.direct_requests_session() as session:
                proxy_kwargs = network_proxy.apply_requests_proxy(
                    session, url, channel="fonts",
                )
                with session.get(
                    url,
                    stream=True,
                    timeout=timeout,
                    headers={"User-Agent": "GA-Hub-FontManager/1.0"},
                    **proxy_kwargs,
                ) as resp:
                    resp.raise_for_status()
                    chunks: list[bytes] = []
                    for chunk in resp.iter_content(chunk_size=65536):
                        if not chunk:
                            continue
                        chunks.append(chunk)
                        if on_chunk is not None:
                            on_chunk(len(chunk))
                    blob = b"".join(chunks)
                    if expected_sha256:
                        digest = hashlib.sha256(blob).hexdigest()
                        if digest != expected_sha256:
                            raise ValueError(f"Checksum mismatch for {url}: {digest}")
                    return blob
        except Exception as exc:
            last_exc = exc
            log.warning("font asset fetch failed from %s: %s", url, exc)
    assert last_exc is not None
    raise last_exc


def _clamp_int(value: Any, lo: int, hi: int, default: int) -> int:
    try:
        parsed = int(round(float(value)))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, parsed))


def _asset_to_face(asset: dict[str, Any]) -> dict[str, Any]:
    face: dict[str, Any] = {
        "family": asset["family"],
        "file": asset["file"],
        "weight": asset["weight"],
        "style": asset["style"],
        "format": _font_format(asset["file"]),
    }
    if "unicodeRange" in asset:
        face["unicodeRange"] = asset["unicodeRange"]
    return face


def _download_assets_to_dir(
    assets: tuple[dict[str, Any], ...],
    target_dir: Path,
    progress: Any,
) -> list[dict[str, Any]]:
    faces: list[dict[str, Any]] = []
    for asset in assets:
        blob = _download_bytes(asset["urls"], expected_sha256=asset["sha256"], on_chunk=progress)
        _check_magic(blob)
        (target_dir / asset["file"]).write_bytes(blob)
        faces.append(_asset_to_face(asset))
    return faces


def _latin_faces_from_dir(target_dir: Path, progress: Any) -> list[dict[str, Any]]:
    return _download_assets_to_dir(LATIN_MONO_ASSETS, target_dir, progress)


def _parse_css_faces(
    css_text: str,
    *,
    weight: str,
    extracted: set[str] | None = None,
) -> list[tuple[str, str, str | None]]:
    jobs: list[tuple[str, str, str | None]] = []
    for match in CSS_FACE_RE.finditer(css_text):
        block = match.group(1)
        url_m = CSS_URL_RE.search(block)
        if not url_m:
            continue
        fname = Path(url_m.group(1)).name
        if not FILENAME_RE.match(fname):
            continue
        if extracted is not None and fname not in extracted:
            continue
        ur_m = CSS_UNICODE_RE.search(block)
        ur = " ".join(ur_m.group(1).split()) if ur_m else None
        jobs.append((fname, weight, ur))
    return jobs


def _install_harmonyos(stage_dir: Path, progress: Any) -> dict[str, Any]:
    faces = _download_assets_to_dir(HARMONYOS_ASSETS, stage_dir, progress)
    return {
        "pack_id": "harmonyos-sans-sc",
        "name": CATALOG_BY_ID["harmonyos-sans-sc"].name,
        "role": "cjk",
        "mode": "enhanced",
        "faces": faces,
    }


def _install_tarball_sc(
    stage_dir: Path,
    progress: Any,
    *,
    pack_id: str,
    tarball_spec: dict[str, Any],
    css_member: str,
    woff_prefix: str,
    weight: str,
) -> dict[str, Any]:
    faces: list[dict[str, Any]] = []
    tgz = _download_bytes(
        tarball_spec["urls"],
        expected_sha256=tarball_spec["sha256"],
        on_chunk=progress,
    )
    css_text = ""
    extracted: set[str] = set()
    with tarfile.open(fileobj=io.BytesIO(tgz), mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            if member.name == css_member:
                f = tf.extractfile(member)
                if f is not None:
                    css_text = f.read().decode("utf-8", errors="ignore")
            elif member.name.startswith(woff_prefix) and member.name.endswith(".woff2"):
                fname = Path(member.name).name
                if not FILENAME_RE.match(fname):
                    continue
                f = tf.extractfile(member)
                if f is None:
                    continue
                blob = f.read()
                _check_magic(blob)
                (stage_dir / fname).write_bytes(blob)
                extracted.add(fname)
    jobs = _parse_css_faces(css_text, weight=weight, extracted=extracted)
    for fname, face_weight, ur in jobs:
        face: dict[str, Any] = {
            "family": "GA CJK Sans",
            "file": fname,
            "weight": face_weight,
            "style": "normal",
            "format": "woff2",
        }
        if ur:
            face["unicodeRange"] = ur
        faces.append(face)
    if not faces:
        raise ValueError(f"{pack_id} package produced no valid font slices")
    return {
        "pack_id": pack_id,
        "name": CATALOG_BY_ID[pack_id].name,
        "role": "cjk",
        "mode": "enhanced",
        "faces": faces,
    }


def _install_noto_sc(stage_dir: Path, progress: Any) -> dict[str, Any]:
    return _install_tarball_sc(
        stage_dir,
        progress,
        pack_id="noto-sans-sc",
        tarball_spec=NOTO_SC_TARBALL,
        css_member="package/wght.css",
        woff_prefix="package/files/",
        weight="100 900",
    )


def _install_noto_serif_sc(stage_dir: Path, progress: Any) -> dict[str, Any]:
    return _install_tarball_sc(
        stage_dir,
        progress,
        pack_id="noto-serif-sc",
        tarball_spec=NOTO_SERIF_SC_TARBALL,
        css_member="package/wght.css",
        woff_prefix="package/files/",
        weight="100 900",
    )


def _install_lxgw_wenkai_screen(stage_dir: Path, progress: Any) -> dict[str, Any]:
    return _install_tarball_sc(
        stage_dir,
        progress,
        pack_id="lxgw-wenkai-screen",
        tarball_spec=LXGW_WENKAI_SCREEN_TARBALL,
        css_member="package/font.css",
        woff_prefix="package/",
        weight="400",
    )


def _install_misans(stage_dir: Path, progress: Any) -> dict[str, Any]:
    faces: list[dict[str, Any]] = []
    jobs: list[tuple[str, str, str | None]] = []
    for css_name, weight in MISANS_CSS_VARIANTS:
        css_urls = tuple(urljoin(base, css_name) for base in MISANS_BASE_URLS)
        css_text = _download_bytes(css_urls).decode("utf-8", errors="ignore")
        jobs.extend(_parse_css_faces(css_text, weight=weight))
    if not jobs:
        raise ValueError("MiSans CSS produced no valid font chunks")

    def fetch_one(fname: str) -> bytes:
        urls = tuple(urljoin(base, fname) for base in MISANS_BASE_URLS)
        blob = _download_bytes(urls, on_chunk=progress)
        _check_magic(blob)
        return blob

    unique_names = list(dict.fromkeys(fname for fname, _, _ in jobs))
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(fetch_one, unique_names))
    for fname, blob in zip(unique_names, results):
        (stage_dir / fname).write_bytes(blob)

    for fname, weight, ur in jobs:
        face: dict[str, Any] = {
            "family": "GA CJK Sans",
            "file": fname,
            "weight": weight,
            "style": "normal",
            "format": "woff2",
        }
        if ur:
            face["unicodeRange"] = ur
        faces.append(face)
    return {
        "pack_id": "misans",
        "name": CATALOG_BY_ID["misans"].name,
        "role": "cjk",
        "mode": "enhanced",
        "faces": faces,
    }


def _install_asset_pack(
    pack_id: str,
    assets: tuple[dict[str, Any], ...],
    stage_dir: Path,
    progress: Any,
) -> dict[str, Any]:
    spec = CATALOG_BY_ID[pack_id]
    faces = _download_assets_to_dir(assets, stage_dir, progress)
    return {
        "pack_id": pack_id,
        "name": spec.name,
        "role": spec.role,
        "mode": spec.mode,
        "faces": faces,
    }


_INSTALLERS: dict[str, Any] = {
    "harmonyos-sans-sc": _install_harmonyos,
    "noto-sans-sc": _install_noto_sc,
    "misans": _install_misans,
    "noto-serif-sc": _install_noto_serif_sc,
    "lxgw-wenkai-screen": _install_lxgw_wenkai_screen,
    **{
        pid: (lambda stage, progress, _pid=pid, _assets=assets: _install_asset_pack(_pid, _assets, stage, progress))
        for pid, assets in {**LATIN_ASSET_PACKS, **MONO_ASSET_PACKS}.items()
    },
}


class FontManager:
    """Thread- and process-safe store for optional UI font packs."""

    def __init__(self, root: Path | None = None):
        self.root = (root or font_root()).resolve()
        self.packs_dir = self.root / "packs"
        self.preview_dir = self.root / ".preview-cache"
        self.prefs_path = self.root / "preferences.json"
        self.task_path = self.root / "download-task.json"

    def _ensure_dirs(self) -> None:
        self.packs_dir.mkdir(parents=True, exist_ok=True)

    def _clear_preview_cache(self, pack_id: str) -> None:
        pdir = self.preview_dir / pack_id
        if pdir.exists():
            shutil.rmtree(pdir, ignore_errors=True)

    def _pack_role(self, pack_id: str) -> str:
        spec = CATALOG_BY_ID.get(pack_id)
        if spec is not None:
            return spec.role
        manifest = self._installed_manifest(pack_id)
        if manifest and manifest.get("role") in FONT_ROLES:
            return str(manifest["role"])
        return "cjk"

    def _prefs(self) -> dict[str, Any]:
        data = _read_json(self.prefs_path)
        legacy_active = str(data.get("active_pack") or "system")
        has_split = any(k in data for k in ("active_cjk_pack", "active_latin_pack", "active_mono_pack"))
        if has_split:
            cjk = str(data.get("active_cjk_pack") or "system")
            latin = str(data.get("active_latin_pack") or "system")
            mono = str(data.get("active_mono_pack") or "system")
        else:
            cjk = "system"
            latin = "system"
            mono = "system"
            if legacy_active == "latin-only":
                latin = "inter"
                mono = "jetbrains-mono"
            elif legacy_active in CATALOG_BY_ID:
                spec_role = CATALOG_BY_ID[legacy_active].role
                if spec_role == "cjk":
                    cjk = legacy_active
                elif spec_role == "latin":
                    latin = legacy_active
                elif spec_role == "mono":
                    mono = legacy_active
            elif legacy_active == "custom":
                cjk = "custom"

        bold = str(data.get("bold_style") or "restrained")
        if bold not in BOLD_STYLES:
            bold = "restrained"
        body_weight = _clamp_int(
            data.get("body_weight"), BODY_WEIGHT_MIN, BODY_WEIGHT_MAX, BODY_WEIGHT_DEFAULT,
        )
        default_bold_weight = DEFAULT_BOLD_WEIGHT_BY_STYLE[bold]
        bold_weight = _clamp_int(
            data.get("bold_weight"), BOLD_WEIGHT_MIN, BOLD_WEIGHT_MAX, default_bold_weight,
        )
        ui_font_pack = str(data.get("ui_font_pack") or "system")
        return {
            "active_pack": cjk if cjk != "system" else (latin if latin != "system" else mono),
            "active_cjk_pack": cjk,
            "active_latin_pack": latin,
            "active_mono_pack": mono,
            "ui_font_pack": ui_font_pack,
            "bold_style": bold,
            "body_weight": body_weight,
            "bold_weight": bold_weight,
        }

    def _save_prefs(self, prefs: dict[str, Any]) -> dict[str, Any]:
        self._ensure_dirs()
        cjk = prefs.get("active_cjk_pack", "system")
        latin = prefs.get("active_latin_pack", "system")
        mono = prefs.get("active_mono_pack", "system")
        prefs["active_pack"] = cjk if cjk != "system" else (latin if latin != "system" else mono)
        atomic_json(self.prefs_path, prefs)
        return prefs

    def _installed_manifest(self, pack_id: str) -> dict[str, Any] | None:
        if not PACK_ID_RE.match(pack_id):
            return None
        pdir = self.packs_dir / pack_id
        manifest = _read_json(pdir / "manifest.json")
        faces = manifest.get("faces")
        if not isinstance(faces, list) or not faces:
            return None
        return manifest

    def download_status(self) -> dict[str, Any] | None:
        task = _read_json(self.task_path)
        if task.get("phase") == "downloading":
            try:
                with FileMutex(self.root / "download.lock", timeout=0):
                    task = _read_json(self.task_path)
                    if task.get("phase") == "downloading":
                        task.update(
                            phase="error",
                            updated_at=time.time(),
                            error="上次字体下载已中断，可重新下载；当前字体不受影响。",
                        )
                        atomic_json(self.task_path, task)
            except TimeoutError:
                pass
        return task or None

    def _slot_key(self, role: str) -> str:
        return f"active_{role}_pack"

    def state(self) -> dict[str, Any]:
        prefs = self._prefs()
        active_cjk = prefs["active_cjk_pack"]
        active_latin = prefs["active_latin_pack"]
        active_mono = prefs["active_mono_pack"]
        if active_cjk != "system" and self._installed_manifest(active_cjk) is None:
            active_cjk = "system"
        if active_latin != "system" and self._installed_manifest(active_latin) is None:
            active_latin = "system"
        if active_mono != "system" and self._installed_manifest(active_mono) is None:
            active_mono = "system"
        ui_font_pack = prefs["ui_font_pack"]
        if ui_font_pack not in ("system", "follow-chat") and self._installed_manifest(ui_font_pack) is None:
            ui_font_pack = "system"
        active_by_role = {"cjk": active_cjk, "latin": active_latin, "mono": active_mono}

        packs: list[dict[str, Any]] = []
        for spec in CATALOG:
            manifest = self._installed_manifest(spec.id)
            pdir = self.packs_dir / spec.id
            installed = manifest is not None
            packs.append({
                "id": spec.id,
                "role": spec.role,
                "name": spec.name,
                "summary": spec.summary,
                "license": spec.license,
                "mode": spec.mode,
                "approx_bytes": spec.approx_bytes,
                "installed": installed,
                "installed_bytes": _dir_size(pdir) if installed else 0,
                "active": active_by_role[spec.role] == spec.id,
                "removable": True,
                "variable": spec.variable,
                "weight_range": spec.weight_range,
                "category": spec.category,
            })
        custom_manifest = self._installed_manifest("custom")
        if custom_manifest is not None:
            cdir = self.packs_dir / "custom"
            crole = str(custom_manifest.get("role") or "cjk")
            if crole not in FONT_ROLES:
                crole = "cjk"
            custom_summary = (
                "Gyra Studio 0123456789 · 从本机导入的自定义西文字体文件。"
                if crole == "latin"
                else "const font = 0123 => ok; · 从本机导入的自定义等宽字体文件。"
                if crole == "mono"
                else "从本机导入的自定义字体文件。"
            )
            packs.append({
                "id": "custom",
                "role": crole,
                "name": str(custom_manifest.get("name") or "本地导入字体"),
                "summary": custom_summary,
                "license": "Local",
                "mode": str(custom_manifest.get("mode") or "enhanced"),
                "approx_bytes": _dir_size(cdir),
                "installed": True,
                "installed_bytes": _dir_size(cdir),
                "active": active_by_role[crole] == "custom",
                "removable": True,
                "variable": True,
                "weight_range": "100 900",
                "category": "本地导入",
            })
        active_pack = active_cjk if active_cjk != "system" else (active_latin if active_latin != "system" else active_mono)
        return {
            "active_pack": active_pack,
            "active_cjk_pack": active_cjk,
            "active_latin_pack": active_latin,
            "active_mono_pack": active_mono,
            "ui_font_pack": ui_font_pack,
            "bold_style": prefs["bold_style"],
            "body_weight": prefs["body_weight"],
            "bold_weight": prefs["bold_weight"],
            "packs": packs,
            "download": self.download_status(),
        }

    def _install_one_pack(self, pack_id: str, on_chunk: Any) -> int:
        with tempfile.TemporaryDirectory(prefix=f"{pack_id}-", dir=self.root) as tmp:
            stage = Path(tmp)
            manifest = _INSTALLERS[pack_id](stage, on_chunk)
            atomic_json(stage / "manifest.json", manifest)
            dest = self.packs_dir / pack_id
            backup = self.root / f"{pack_id}.old"
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
            if dest.exists():
                os.replace(dest, backup)
            try:
                os.replace(stage, dest)
            except Exception:
                if backup.exists() and not dest.exists():
                    os.replace(backup, dest)
                raise
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
        self._clear_preview_cache(pack_id)
        return _dir_size(self.packs_dir / pack_id)

    def _run_download_worker(
        self,
        *,
        initial_task: dict[str, Any],
        thread_name: str,
        runner: Any,
    ) -> dict[str, Any]:
        self._ensure_dirs()
        with FileMutex(self.root / "download-start.lock", timeout=2):
            cur = self.download_status()
            if cur and cur.get("phase") == "downloading":
                return self.state()
            ready = threading.Event()

            def worker() -> None:
                try:
                    with FileMutex(self.root / "download.lock", timeout=0):
                        task: dict[str, Any] = dict(initial_task)
                        atomic_json(self.task_path, task)
                        ready.set()
                        progress_lock = threading.Lock()
                        last_flush = 0.0

                        def on_chunk(n: int) -> None:
                            nonlocal last_flush
                            with progress_lock:
                                task["received_bytes"] += n
                                now = time.monotonic()
                                if now - last_flush >= 0.2:
                                    task["updated_at"] = time.time()
                                    atomic_json(self.task_path, task)
                                    last_flush = now

                        def update_task(**fields: Any) -> None:
                            with progress_lock:
                                task.update(fields)
                                task["updated_at"] = time.time()
                                atomic_json(self.task_path, task)

                        runner(task, on_chunk, update_task)
                except Exception as exc:
                    pack_label = str(initial_task.get("pack_id") or "all")
                    log.warning("font pack download failed (%s): %s", pack_label, exc)
                    task = _read_json(self.task_path) or dict(initial_task)
                    task.update(
                        phase="error",
                        updated_at=time.time(),
                        error=str(exc) or "下载失败，请检查网络或代理后重试。",
                    )
                    atomic_json(self.task_path, task)
                finally:
                    ready.set()

            threading.Thread(target=worker, daemon=True, name=thread_name).start()
            ready.wait(timeout=2)
        return self.state()

    def start_download(self, pack_id: str) -> dict[str, Any]:
        if pack_id not in _INSTALLERS:
            raise ValueError(f"未知字体包: {pack_id}")
        spec = CATALOG_BY_ID[pack_id]
        initial_task: dict[str, Any] = {
            "pack_id": pack_id,
            "phase": "downloading",
            "received_bytes": 0,
            "total_bytes": spec.approx_bytes,
            "updated_at": time.time(),
            "error": None,
            "queue_index": None,
            "queue_total": None,
            "current_name": spec.name,
        }

        def runner(_task: dict[str, Any], on_chunk: Any, update_task: Any) -> None:
            installed_bytes = self._install_one_pack(pack_id, on_chunk)
            prefs = self._prefs()
            prefs[self._slot_key(spec.role)] = pack_id
            self._save_prefs(prefs)
            update_task(
                phase="ready",
                received_bytes=installed_bytes,
                total_bytes=installed_bytes,
                error=None,
            )

        return self._run_download_worker(
            initial_task=initial_task,
            thread_name=f"font-dl-{pack_id}",
            runner=runner,
        )

    def start_download_all(self, *, role: str | None = None) -> dict[str, Any]:
        if role is not None and role not in FONT_ROLES:
            raise ValueError(f"不支持的字体分类: {role}")
        pending = [
            spec
            for spec in CATALOG
            if (role is None or spec.role == role) and self._installed_manifest(spec.id) is None
        ]
        if not pending:
            return self.state()
        total_approx = sum(spec.approx_bytes for spec in pending)
        initial_task: dict[str, Any] = {
            "pack_id": "all",
            "phase": "downloading",
            "received_bytes": 0,
            "total_bytes": total_approx,
            "updated_at": time.time(),
            "error": None,
            "queue_index": 1,
            "queue_total": len(pending),
            "current_name": pending[0].name,
        }

        def runner(task: dict[str, Any], on_chunk: Any, update_task: Any) -> None:
            completed_bytes = 0
            for idx, spec in enumerate(pending, start=1):
                if self._installed_manifest(spec.id) is not None:
                    continue
                update_task(
                    queue_index=idx,
                    queue_total=len(pending),
                    current_name=spec.name,
                )
                self._install_one_pack(spec.id, on_chunk)
                completed_bytes += _dir_size(self.packs_dir / spec.id)
                task["received_bytes"] = max(int(task.get("received_bytes") or 0), completed_bytes)
            final_bytes = max(int(task.get("received_bytes") or 0), completed_bytes)
            update_task(
                phase="ready",
                received_bytes=final_bytes,
                total_bytes=final_bytes,
                queue_index=len(pending),
                queue_total=len(pending),
                current_name=None,
                error=None,
            )

        return self._run_download_worker(
            initial_task=initial_task,
            thread_name=f"font-dl-all-{role or 'all'}",
            runner=runner,
        )

    def activate(self, pack_id: str, *, role: str | None = None) -> dict[str, Any]:
        if pack_id == "system":
            if role is not None and role not in FONT_ROLES:
                raise ValueError(f"不支持的字体分类: {role}")
            prefs = self._prefs()
            if role is not None:
                prefs[self._slot_key(role)] = "system"
            else:
                prefs["active_cjk_pack"] = "system"
                prefs["active_latin_pack"] = "system"
                prefs["active_mono_pack"] = "system"
            self._save_prefs(prefs)
            return self.state()
        if self._installed_manifest(pack_id) is None:
            raise FileNotFoundError(f"字体包尚未安装: {pack_id}")
        target_role = role if role in FONT_ROLES else self._pack_role(pack_id)
        prefs = self._prefs()
        prefs[self._slot_key(target_role)] = pack_id
        self._save_prefs(prefs)
        return self.state()

    def set_preferences(
        self,
        *,
        bold_style: str | None = None,
        body_weight: int | None = None,
        bold_weight: int | None = None,
        ui_font_pack: str | None = None,
    ) -> dict[str, Any]:
        prefs = self._prefs()
        if bold_style is not None:
            if bold_style not in BOLD_STYLES:
                raise ValueError("不支持的字重策略")
            prefs["bold_style"] = bold_style
            if bold_weight is None:
                prefs["bold_weight"] = DEFAULT_BOLD_WEIGHT_BY_STYLE[bold_style]
        if body_weight is not None:
            if not (BODY_WEIGHT_MIN <= body_weight <= BODY_WEIGHT_MAX):
                raise ValueError(f"正文字重必须在 {BODY_WEIGHT_MIN}–{BODY_WEIGHT_MAX} 之间")
            prefs["body_weight"] = int(body_weight)
        if bold_weight is not None:
            if not (BOLD_WEIGHT_MIN <= bold_weight <= BOLD_WEIGHT_MAX):
                raise ValueError(f"加粗字重必须在 {BOLD_WEIGHT_MIN}–{BOLD_WEIGHT_MAX} 之间")
            prefs["bold_weight"] = int(bold_weight)
        if ui_font_pack is not None:
            if ui_font_pack not in ("system", "follow-chat"):
                if not PACK_ID_RE.match(ui_font_pack):
                    raise ValueError("无效的 UI 字体标识")
                if self._installed_manifest(ui_font_pack) is None:
                    raise ValueError(f"UI 字体包尚未安装: {ui_font_pack}")
            prefs["ui_font_pack"] = ui_font_pack
        self._save_prefs(prefs)
        return self.state()

    def delete_pack(self, pack_id: str) -> dict[str, Any]:
        if not PACK_ID_RE.match(pack_id):
            raise ValueError("无效的字体包标识")
        pdir = self.packs_dir / pack_id
        if pdir.exists():
            shutil.rmtree(pdir, ignore_errors=True)
        self._clear_preview_cache(pack_id)
        prefs = self._prefs()
        changed = False
        for r in FONT_ROLES:
            slot = self._slot_key(r)
            if prefs[slot] == pack_id:
                prefs[slot] = "system"
                changed = True
        if prefs.get("ui_font_pack") == pack_id:
            prefs["ui_font_pack"] = "system"
            changed = True
        if changed:
            self._save_prefs(prefs)
        return self.state()

    def import_local(self, filename: str, blob: bytes, *, role: str = "cjk") -> dict[str, Any]:
        if role not in FONT_ROLES:
            role = "cjk"
        clean_name = Path(filename or "custom.woff2").name
        ext = Path(clean_name).suffix.lower()
        if ext not in ALLOWED_LOCAL_EXTS:
            raise ValueError("仅支持导入 .woff2、.ttf 或 .otf 字体文件")
        if len(blob) > MAX_LOCAL_FONT_BYTES:
            raise ValueError("字体文件不能超过 40 MB")
        _check_magic(blob)
        safe_file = f"custom{ext}"
        self._ensure_dirs()
        family_by_role = {
            "cjk": "GA CJK Sans",
            "latin": "GA Latin Sans",
            "mono": "GA Mono",
        }
        with tempfile.TemporaryDirectory(prefix="custom-", dir=self.root) as tmp:
            stage = Path(tmp)
            (stage / safe_file).write_bytes(blob)
            manifest = {
                "pack_id": "custom",
                "name": f"本地导入：{clean_name}",
                "role": role,
                "mode": "enhanced" if role == "cjk" else "latin-enhanced",
                "faces": [{
                    "family": family_by_role[role],
                    "file": safe_file,
                    "weight": "100 900",
                    "style": "normal",
                    "format": _font_format(safe_file),
                }],
            }
            atomic_json(stage / "manifest.json", manifest)
            dest = self.packs_dir / "custom"
            if dest.exists():
                shutil.rmtree(dest, ignore_errors=True)
            os.replace(stage, dest)
        prefs = self._prefs()
        prefs[self._slot_key(role)] = "custom"
        self._save_prefs(prefs)
        return self.state()

    def manifest(self, pack_id: str) -> dict[str, Any]:
        manifest = self._installed_manifest(pack_id)
        if manifest is None:
            raise FileNotFoundError(f"字体包不存在或未安装: {pack_id}")
        return manifest

    def resolve_file(self, pack_id: str, filename: str) -> Path:
        if not PACK_ID_RE.match(pack_id) or not FILENAME_RE.match(filename):
            raise ValueError("无效的字体文件路径")
        base = (self.packs_dir / pack_id).resolve()
        target = (base / filename).resolve()
        if target.parent != base or not target.is_file():
            raise FileNotFoundError("字体文件不存在")
        return target

    def _build_preview_spec(self, pack_id: str) -> tuple[dict[str, Any], dict[str, list[str]]]:
        spec = CATALOG_BY_ID[pack_id]
        faces: list[dict[str, Any]] = []
        sources: dict[str, list[str]] = {}

        def register_assets(assets: tuple[dict[str, Any], ...]) -> None:
            for asset in assets:
                faces.append(_asset_to_face(asset))
                sources[asset["file"]] = list(asset["urls"])

        def register_css_slices(css_urls: tuple[str, ...], file_bases: tuple[str, ...], weight: str) -> None:
            css_text = _download_bytes(css_urls).decode("utf-8", errors="ignore")
            jobs = _parse_css_faces(css_text, weight=weight)
            if not jobs:
                raise ValueError(f"{pack_id} 预览清单为空")
            for fname, face_weight, ur in jobs:
                sources.setdefault(fname, [urljoin(base, fname) for base in file_bases])
                face: dict[str, Any] = {
                    "family": "GA CJK Sans",
                    "file": fname,
                    "weight": face_weight,
                    "style": "normal",
                    "format": "woff2",
                }
                if ur:
                    face["unicodeRange"] = ur
                faces.append(face)

        if pack_id in LATIN_ASSET_PACKS:
            register_assets(LATIN_ASSET_PACKS[pack_id])
        elif pack_id in MONO_ASSET_PACKS:
            register_assets(MONO_ASSET_PACKS[pack_id])
        elif pack_id == "harmonyos-sans-sc":
            register_assets((HARMONYOS_ASSETS[0],))
        elif pack_id == "misans":
            for css_name, weight in MISANS_CSS_VARIANTS:
                register_css_slices(
                    tuple(urljoin(base, css_name) for base in MISANS_BASE_URLS),
                    MISANS_BASE_URLS,
                    weight,
                )
        elif pack_id == "noto-sans-sc":
            register_css_slices(NOTO_SC_TARBALL["css_urls"], NOTO_SC_TARBALL["files_bases"], "100 900")
        elif pack_id == "noto-serif-sc":
            register_css_slices(NOTO_SERIF_SC_TARBALL["css_urls"], NOTO_SERIF_SC_TARBALL["files_bases"], "100 900")
        elif pack_id == "lxgw-wenkai-screen":
            register_css_slices(
                LXGW_WENKAI_SCREEN_TARBALL["preview_css_urls"],
                LXGW_WENKAI_SCREEN_TARBALL["preview_bases"],
                "400",
            )
        else:
            raise ValueError(f"不支持预览的字体包: {pack_id}")

        manifest = {
            "pack_id": pack_id,
            "name": spec.name,
            "role": spec.role,
            "mode": spec.mode,
            "faces": faces,
        }
        return manifest, sources

    def preview_manifest(self, pack_id: str) -> dict[str, Any]:
        if not PACK_ID_RE.match(pack_id):
            raise ValueError("无效的字体包标识")
        installed = self._installed_manifest(pack_id)
        if installed is not None:
            return installed
        if pack_id not in CATALOG_BY_ID:
            raise FileNotFoundError(f"字体包不存在: {pack_id}")
        cdir = self.preview_dir / pack_id
        cached_manifest = _read_json(cdir / "manifest.json")
        cached_sources = _read_json(cdir / "preview_sources.json")
        if (
            isinstance(cached_manifest.get("faces"), list)
            and cached_manifest["faces"]
            and isinstance(cached_sources, dict)
            and cached_sources
        ):
            return cached_manifest
        manifest, sources = self._build_preview_spec(pack_id)
        cdir.mkdir(parents=True, exist_ok=True)
        atomic_json(cdir / "preview_sources.json", sources)
        atomic_json(cdir / "manifest.json", manifest)
        return manifest

    def resolve_preview_file(self, pack_id: str, filename: str) -> Path:
        if not PACK_ID_RE.match(pack_id) or not FILENAME_RE.match(filename):
            raise ValueError("无效的字体文件路径")
        if self._installed_manifest(pack_id) is not None:
            return self.resolve_file(pack_id, filename)
        if pack_id not in CATALOG_BY_ID:
            raise FileNotFoundError("字体包不存在")
        cdir = (self.preview_dir / pack_id).resolve()
        target = (cdir / filename).resolve()
        if target.parent != cdir:
            raise ValueError("无效的字体文件路径")
        if target.is_file():
            return target
        sources = _read_json(cdir / "preview_sources.json")
        if not sources:
            self.preview_manifest(pack_id)
            sources = _read_json(cdir / "preview_sources.json")
        urls = sources.get(filename)
        if not isinstance(urls, list) or not urls:
            raise FileNotFoundError("预览字体切片不存在")
        blob = _download_bytes(tuple(str(u) for u in urls))
        _check_magic(blob)
        cdir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=cdir, delete=False) as tmp:
            tmp.write(blob)
            tmp_path = Path(tmp.name)
        os.replace(tmp_path, target)
        return target


def default_font_manager() -> FontManager:
    return FontManager()
