"""D-015 §6：统计模式（卡组 provider = offline）的路演页上不出现「AI」，改称「系统」；平台名「OpenCSG AI Gateway」不算。

- 静态：页面源码里写死的「AI」只能出现在 who() 里（按卡组切换）和注释里。
- 动态（无头浏览器、只放行本机）：统计模式卡组的主卡（对的整改，含推送、核查、翻牌、效果定格、月度小结）和空白卡各跑一遍自动脚本，
  每 0.2 秒取一次整页可见文字（含各定格层），去掉平台名后不得有「AI」；
  同时用流程演示卡组核对平台卡组的写法没变（开场仍是「AI 来找」）。
"""
import re
import time
from pathlib import Path

import pytest

DEV = Path(__file__).resolve().parent.parent
TM = DEV / "onedept" / "web" / "static" / "tm"
PLATFORM = "OpenCSG AI Gateway"


def _strip_comments_js(src: str) -> str:
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return "\n".join(l.split("//", 1)[0] if "//" in l and "http" not in l else l for l in src.splitlines())


def test_page_source_has_no_hardcoded_ai():
    html = re.sub(r"<!--.*?-->", "", (TM / "index.html").read_text(encoding="utf-8"), flags=re.S)
    assert "AI" not in html.replace(PLATFORM, "")
    js = _strip_comments_js((TM / "tm.js").read_text(encoding="utf-8")).replace(PLATFORM, "")
    lines = [l.strip() for l in js.splitlines() if "AI" in l]
    assert lines == ["function who() { return S.deck && S.deck.provider === 'offline' ? '系统' : 'AI '; }"], lines


def _collect_text(page, seconds_max: float = 150) -> tuple[set[str], dict]:
    seen: set[str] = set()
    t0 = time.time()
    state = {}
    while time.time() - t0 < seconds_max:
        seen.add(page.evaluate("document.body.innerText"))
        state = page.evaluate("() => { const s = window.__tm || {}; return {phase: s.phase, done: !!s.done, "
                              "kinds: (s.freezeLog || []).map(f => f.kind || f), errors: s.errors || []}; }")
        if state["done"]:
            seen.add(page.evaluate("document.body.innerText"))
            break
        time.sleep(0.2)
    return seen, state


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    pytest.importorskip("playwright.sync_api", reason="要 playwright：pip install -r requirements-e6.txt")
    from onedept.demo import rehearse
    decks = DEV / "decks"
    if not (decks / "offline-d013" / "deck.json").exists():
        pytest.skip("没有统计模式卡组 decks/offline-d013")
    tmp = tmp_path_factory.mktemp("tmtext")
    with pytest.MonkeyPatch.context() as mp:      # 子进程不读 dev/.env.local（里面有真 Key）
        mp.setenv("OPC_ENV_FILE", str(tmp / "no-such.env.local"))
        proc, port = rehearse.start_server(tmp / "data", decks)
    try:
        rehearse.wait_http(port)
        yield f"http://127.0.0.1:{port}"
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def _run(server, deck: str, card: str, fix: str | None, speed: int = 8):
    from urllib.parse import urlparse

    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        br = pw.chromium.launch(headless=True)
        ctx = br.new_context(viewport={"width": 1280, "height": 720})
        ctx.route("**/*", lambda r: r.continue_() if (urlparse(r.request.url).hostname or "") in ("127.0.0.1", "localhost")
                  else r.abort("internetdisconnected"))
        page = ctx.new_page()
        q = f"deck={deck}&auto=1&pitch=1&card={card}&speed={speed}" + (f"&fix={fix}" if fix else "")
        page.goto(f"{server}/tm?{q}", wait_until="domcontentloaded")
        texts, state = _collect_text(page)
        ctx.close()
        br.close()
    return texts, state


def _ai_lines(texts: set[str]) -> list[str]:
    out = set()
    for t in texts:
        for line in t.replace(PLATFORM, "").splitlines():
            if "AI" in line:
                out.add(line.strip()[:80])
    return sorted(out)


def test_offline_pitch_page_never_says_ai(server):
    import json
    deck = json.loads((DEV / "decks" / "offline-d013" / "deck.json").read_text(encoding="utf-8"))
    assert deck["provider"] == "offline"
    main = next(c["card_id"] for c in deck["cards"] if not c.get("blank"))
    blank = next(c["card_id"] for c in deck["cards"] if c.get("blank"))
    for card, fix in ((main, "correct"), (blank, None)):
        texts, state = _run(server, "offline-d013", card, fix)
        assert state["done"] and state["phase"] == "summary" and not state["errors"], state
        joined = "\n".join(texts)
        assert "系统来找" in joined                               # 开场
        if fix:
            assert "系统主动推送" in joined and "首次推送" in joined   # 推送定格、翻牌
            assert {"push", "reveal", "effect_end"} <= set(state["kinds"]), state["kinds"]
        assert _ai_lines(texts) == [], (card, _ai_lines(texts))


def test_platform_and_mock_decks_keep_ai_wording(server):
    if not (DEV / "decks" / "dev-mock-d013" / "deck.json").exists():
        pytest.skip("没有流程演示卡组 decks/dev-mock-d013")
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        br = pw.chromium.launch(headless=True)
        page = br.new_page(viewport={"width": 1280, "height": 720})
        page.goto(f"{server}/tm?deck=dev-mock-d013&pitch=1", wait_until="domcontentloaded")
        page.wait_for_function("document.querySelector('#whoFind').textContent.length > 0", timeout=10000)
        assert page.inner_text("#whoFind") == "AI 来找"
        assert page.inner_text("#hidH2").startswith("AI 看不到这张牌")
        br.close()
