"""UI v2.1 U5 Hero (P35), accessibility, reduced-motion, i18n parity & smoke tests (P76)."""

from __future__ import annotations

import html as htmllib
import re
import uuid
from html.parser import HTMLParser
from pathlib import Path

from fastapi.testclient import TestClient

from tsov.web import create_app
from unit._cleanup import rmtree_force

ROOT = Path(__file__).resolve().parents[3]
STATIC_DIR = ROOT / "tsov" / "web" / "static"
JS_DIR = STATIC_DIR / "js"


class _HtmlInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.stack: list[tuple[str, bool, list[str], dict[str, str | None]]] = []
        self.i18n_keys: list[tuple[str, str]] = []
        self.icon_buttons_missing_aria: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if "data-i18n-title" in attr_map and attr_map.get("title"):
            self.i18n_keys.append(("title", htmllib.unescape(attr_map["title"] or "")))
        if "data-i18n-placeholder" in attr_map and attr_map.get("placeholder"):
            self.i18n_keys.append(("placeholder", htmllib.unescape(attr_map["placeholder"] or "")))
        if attr_map.get("aria-label"):
            self.i18n_keys.append(("aria-label", htmllib.unescape(attr_map["aria-label"] or "")))
        self.stack.append((tag, "data-i18n" in attr_map, [], attr_map))

    def handle_data(self, data: str) -> None:
        if self.stack and self.stack[-1][1]:
            text = data.strip()
            if text:
                self.stack[-1][2].append(text)
        if data.strip():
            for idx in range(len(self.stack) - 1, -1, -1):
                if self.stack[idx][0] == "button":
                    self.stack[idx][3]["_has_text"] = "1"
                    break

    def handle_endtag(self, tag: str) -> None:
        if not self.stack:
            return
        cur_tag, is_i18n, texts, attr_map = self.stack.pop()
        if is_i18n and texts:
            for txt in texts:
                self.i18n_keys.append(("text", htmllib.unescape(txt)))
        if cur_tag == "button" and not attr_map.get("_has_text") and not attr_map.get("aria-label"):
            ident = attr_map.get("id") or attr_map.get("data-op") or str(attr_map)
            self.icon_buttons_missing_aria.append(ident)


def test_u5_empty_hero_p35_markup_and_wiring():
    html_src = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for needle in (
        'id="empty-hero"',
        'id="hero-hum"',
        'id="hero-demo"',
        'id="hero-import-midi"',
        'id="hero-import-audio"',
        'id="hero-decompose"',
        'id="hero-audio-check"',
        "哼一段，得到可编辑的完整工程",
        "音频与工程全部留在本地",
    ):
        assert needle in html_src, f"Missing Hero item {needle}"

    main_js = (JS_DIR / "main.js").read_text(encoding="utf-8")
    for sym in (
        "syncEmptyHero",
        "hero-hum",
        "hero-demo",
        "hero-import-midi",
        "hero-import-audio",
        "hero-decompose",
        "hero-audio-check",
        "focus-rec",
    ):
        assert sym in main_js


def test_u5_a11y_listbox_keyboard_nav_and_reduced_motion():
    html_src = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    insp = _HtmlInspector()
    insp.feed(html_src)
    assert not insp.icon_buttons_missing_aria, (
        f"Icon-only buttons missing aria-label: {insp.icon_buttons_missing_aria}"
    )

    timeline_js = (JS_DIR / "timeline.js").read_text(encoding="utf-8")
    for sym in (
        "setAttribute('role', 'listbox')",
        "setAttribute('role', 'option')",
        "'aria-selected'",
        "ArrowDown",
        "ArrowUp",
    ):
        assert sym in timeline_js
    assert "document.addEventListener('keydown'" not in timeline_js

    css = (STATIC_DIR / "css" / "app.css").read_text(encoding="utf-8")
    for needle in (".empty-hero", ".hero-card", "prefers-reduced-motion: reduce", ":focus-visible"):
        assert needle in css


def test_u5_i18n_en_complete_parity_p76():
    html_src = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    en_src = (JS_DIR / "i18n-en.js").read_text(encoding="utf-8")

    # Parse EN dictionary keys including escaped single quotes
    raw_keys = re.findall(r"'((?:\\'|[^'])*)'\s*:", en_src)
    en_keys = {k.replace("\\'", "'") for k in raw_keys}

    insp = _HtmlInspector()
    insp.feed(html_src)

    # Every Chinese string in index.html data-i18n / data-i18n-title / data-i18n-placeholder / aria-label
    # must have an English translation entry in i18n-en.js
    has_cjk = re.compile(r"[\u4e00-\u9fff]")
    missing = [
        (kind, val)
        for kind, val in insp.i18n_keys
        if has_cjk.search(val) and val not in en_keys
    ]
    assert not missing, f"Missing English translations in i18n-en.js: {missing}"


def test_u5_web_app_static_and_meta_smoke(monkeypatch):
    out_dir = ROOT / "output" / f"u5-smoke-{uuid.uuid4().hex[:8]}"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("tsov.webapp.config.AGENT_SESSION_DIR", str(out_dir / "agent-sessions"))
    app = create_app(output_dir=out_dir)
    client = TestClient(app)
    try:
        r_index = client.get("/")
        assert r_index.status_code == 200
        assert 'id="empty-hero"' in r_index.text
        assert 'id="notify-stack"' in r_index.text or 'main.js' in r_index.text

        r_icons = client.get("/icons.svg")
        assert r_icons.status_code == 200
        assert "<symbol" in r_icons.text

        r_css = client.get("/css/app.css")
        assert r_css.status_code == 200

        assert 'src="js/main.js"' in r_index.text
        for module in JS_DIR.rglob("*.js"):
            url = "/" + module.relative_to(STATIC_DIR).as_posix()
            response = client.get(url)
            assert response.status_code == 200, url
            assert "javascript" in response.headers["content-type"], url
            assert response.content == module.read_bytes(), url

        r_meta = client.get("/api/meta")
        assert r_meta.status_code == 200
        meta = r_meta.json()
        assert "programs" in meta and "effect_kinds" in meta
    finally:
        rmtree_force(out_dir)


def test_m1_transport_pause_static_contract():
    """M1：播放/暂停、停止回起点与事件处理的静态契约。"""

    html_src = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    api_src = (JS_DIR / "api.js").read_text(encoding="utf-8")
    playback_src = (JS_DIR / "playback.js").read_text(encoding="utf-8")
    main_src = (JS_DIR / "main.js").read_text(encoding="utf-8")
    en_src = (JS_DIR / "i18n-en.js").read_text(encoding="utf-8")

    assert 'id="btn-play"' in html_src and 'title="播放 / 暂停（Space）"' in html_src
    assert (
        'title="停止并回起点（双击回零；Home 回零）"' in html_src
        and 'aria-label="停止并回起点（双击回零；Home 回零）"' in html_src
    )
    assert "playPause: (name) => post('/api/projects/' + encodeURIComponent(name) + '/play/pause', {})," in api_src
    assert "opts.seek != null" in api_src and "qs.set('seek'" in api_src
    for needle in (
        "api.playPause(store.project)",
        "bus.on('playback_pause'",
        "export async function stopToOrigin",
        "export async function stopToZero",
        "icons.svg#pause",
        "t('暂停')",
    ):
        assert needle in playback_src
    assert "t('播放 / 暂停（停在当前位置）')" in main_src
    for key in (
        '播放 / 暂停（Space）',
        '暂停',
        '停止并回起点（双击回零；Home 回零）',
        '播放 / 暂停（停在当前位置）',
    ):
        assert f"'{key}':" in en_src
