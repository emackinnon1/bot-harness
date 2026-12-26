"""Patchright driver: persistent, headed-under-Xvfb Chromium with a masked persona.

Stealth notes:
- Patchright patches the CDP-level automation leaks Playwright exposes.
- We launch headed (Xvfb) so there is no `--headless` marker in the UA or
  `navigator.webdriver` heuristics.
- The user agent is an x86_64 desktop Chrome string, consistent with the
  viewport/locale/timezone persona. Nothing says ARM, Pi, or headless.
- No remote-debugging port is exposed; profiles persist on a mounted volume so
  logins survive container restarts and no credentials live in this codebase.
"""

from __future__ import annotations

import fcntl
import os

from patchright.async_api import BrowserContext, Page, async_playwright

from bot_harness.config import Persona, Settings

# Flags that remove automation fingerprints without breaking normal browsing.
STEALTH_ARGS = [
    "--no-sandbox",  # required inside Docker; not a detection signal by itself
    "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
    "--password-store=basic",
    "--use-angle=swiftshader-webgl",  # software WebGL, more plausible than --use-gl
    "--force-device-scale-factor=1",
    "--disable-features=TouchEvents",
]


def _init_script(persona: Persona) -> str:
    """JS injected before any page script runs.

    Normalizes navigator properties that would otherwise fingerprint the
    automation environment. Values come from the persona so they stay
    consistent with UA/viewport/locale/timezone.
    """
    return f"""
(() => {{
  // Define on the prototype: navigator's own properties are non-configurable
  // in current Chromium, so defineProperty(navigator, ...) is rejected.
  const proto = Object.getPrototypeOf(navigator);
  try {{
    Object.defineProperty(proto, 'hardwareConcurrency',
      {{ get: () => {persona.hardware_concurrency} }});
    Object.defineProperty(proto, 'deviceMemory', {{ get: () => {persona.device_memory} }});
    Object.defineProperty(proto, 'languages', {{ get: () => ['{persona.locale}', 'en'] }});
    Object.defineProperty(proto, 'language', {{ get: () => '{persona.locale}' }});
    const plugin = (name, filename) => ({{ name, filename, length: 0 }});
    Object.defineProperty(proto, 'plugins', {{
      get: () => [
        plugin('PDF Viewer', 'internal-pdf-viewer'),
        plugin('Chrome PDF Plugin', 'internal-pdf-viewer'),
      ],
    }});
    Object.defineProperty(proto, 'mimeTypes', {{ get: () => [] }});
  }} catch (e) {{ /* best-effort only */ }}
}})();
"""


def _proxy_kwargs(proxy: dict | None) -> dict:
    """Translate a proxies.yaml entry into Patchright proxy kwargs."""
    if not proxy or proxy.get("type") == "wireguard":
        # WireGuard tunnels route at the network layer; nothing to pass here.
        return {}
    server = proxy.get("server", "")
    if not server:
        return {}
    kwargs: dict = {"server": server}
    if proxy.get("username"):
        kwargs["username"] = proxy["username"]
    if proxy.get("password"):
        kwargs["password"] = proxy["password"]
    return kwargs


class ProfileBusy(RuntimeError):
    pass


class BrowserDriver:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._playwright = None
        self.context: BrowserContext | None = None
        self._persona: Persona | None = None
        self._profile_lock = None

    async def launch(self, platform: str, account: str) -> Page:
        """Open (or reuse) a persistent context for one account and return its page."""
        profile_dir = self.settings.profile_dir(platform, account)
        profile_dir.mkdir(parents=True, exist_ok=True)
        lock = (profile_dir / ".harness.lock").open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock.close()
            raise ProfileBusy("Account browser profile is already in use") from None
        self._profile_lock = lock

        from bot_harness.actions.human import seed_for_account

        seed_for_account(f"{platform}/{account}")
        self._playwright = await async_playwright().start()
        persona = self.settings.persona_for(account)
        self._persona = persona
        kwargs: dict = {
            "headless": False,
            "user_agent": persona.user_agent,
            "viewport": {"width": persona.viewport_width, "height": persona.viewport_height},
            "locale": persona.locale,
            "timezone_id": persona.timezone_id,
            "args": STEALTH_ARGS + [f"--lang={persona.accept_language.split(',')[0]}"],
        }
        proxy_kwargs = _proxy_kwargs(self.settings.proxy_for(account))
        if proxy_kwargs:
            kwargs["proxy"] = proxy_kwargs
        executable = os.environ.get("BROWSER_EXECUTABLE_PATH")
        if executable:
            kwargs["executable_path"] = executable
        self.context = await self._playwright.chromium.launch_persistent_context(
            str(profile_dir), **kwargs
        )
        pages = self.context.pages
        page = pages[0] if pages else await self.context.new_page()
        # Tag the page with its driver so human_navigate can re-apply the
        # persona mask after each full page load.
        page._bh_driver = self  # type: ignore[attr-defined]
        try:
            await page.evaluate(_init_script(persona))
        except Exception:  # noqa: BLE001 - best-effort masking only
            pass
        return page

    async def apply_persona_mask(self, page: Page) -> None:
        """Re-apply navigator fingerprint normalization after navigation.

        Overrides applied via evaluate are lost on full page loads, so
        callers must re-apply them after each navigation.
        """
        if self._persona is None:
            return
        try:
            await page.evaluate(_init_script(self._persona))
        except Exception:  # noqa: BLE001 - best-effort masking only
            pass

    async def close(self) -> None:
        try:
            if self.context is not None:
                await self.context.close()
        finally:
            self.context = None
            try:
                if self._playwright is not None:
                    await self._playwright.stop()
            finally:
                self._playwright = None
                if self._profile_lock is not None:
                    self._profile_lock.close()
                    self._profile_lock = None


def persona_from_settings(settings: Settings) -> Persona:
    return settings.persona
