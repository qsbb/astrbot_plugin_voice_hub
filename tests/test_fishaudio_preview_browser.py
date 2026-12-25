"""Actual Chromium DOM checks of preview controls with no external request."""
from pathlib import Path
import re
import pytest

playwright = pytest.importorskip("playwright.sync_api")
PAGES = Path(__file__).resolve().parents[1] / "pages/settings"

def test_fishaudio_preview_without_local_sample_in_real_browser():
    html = (PAGES / "index.html").read_text(encoding="utf-8")
    html = re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.S)
    html = re.sub(r"<link\b[^>]*>", "", html)
    js = (PAGES / "app.js").read_text(encoding="utf-8")
    # Only replace the hosting/bootstrap entry; exercise the actual render,
    # enable/disable and preview request functions on the real Page DOM.
    js = js.replace("init().catch(error => notify(extractErrorMessage(error), 'err'));", "")
    with playwright.sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except playwright.Error as exc:
            pytest.skip(f"Chromium not installed: {exc}")
        try:
            page = browser.new_page()
            page.route("**/*", lambda route: route.abort())
            page.set_content(html)
            page.add_script_tag(path=str(PAGES / 'series-ui.js'))
            page.add_script_tag(content=js)
            page.evaluate("""() => {
                document.querySelector('input[name="tts-backend"][value="fishaudio"]').checked = true;
                state.config = {tts_backend:'fishaudio', fishaudio_reference_id:'b'.repeat(32)};
                state.readiness = {fishaudio_api_key:true};
                state.voices = [];
                document.getElementById('preview-text').value = '虚构试听';
                renderVoices(); updateActionAvailability(); renderReadiness();
            }""")
            assert page.locator("#preview-btn").is_enabled()
            assert "FishAudio 访问密钥" in page.locator("#readiness-list").inner_text()
            assert "MiMo 访问密钥" not in page.locator("#readiness-list").inner_text()
            assert page.locator("#preview-voice").input_value() == "b" * 32
            page.evaluate("""() => {
                state.config.fishaudio_reference_id = '';
                state.config.fishaudio_character = '';
                renderVoices(); updateActionAvailability();
            }""")
            assert page.locator("#preview-btn").is_enabled()
            assert "当前默认音色" in page.locator("#preview-voice option").inner_text()
            submitted = page.evaluate("""async () => {
                window.previewPayload = null;
                bridge = {apiPost: async (_name, payload) => {
                    window.previewPayload = payload;
                    return {success:false,error:'fake fixture'};
                }};
                await preview().catch(() => {});
                return window.previewPayload;
            }""")
            assert submitted["voice_id"] == ""
            page.evaluate("""() => {
                state.readiness.fishaudio_api_key = false;
                updateActionAvailability();
            }""")
            assert page.locator("#preview-btn").is_disabled()
        finally:
            browser.close()
