from pathlib import Path

from bot_harness.config import Settings, load_personas


def test_personas_load_and_are_consistent():
    personas = load_personas(Path("config"))
    assert len(personas) >= 3
    for name, persona in personas.items():
        # UA OS token must match the declared os_string.
        assert persona.os_string in persona.user_agent, f"{name}: UA/OS mismatch"
        assert "Headless" not in persona.user_agent
        assert "arm64" not in persona.user_agent.lower()
        assert "aarch64" not in persona.user_agent.lower()
        # Accept-Language must start with the locale.
        assert persona.accept_language.split(",")[0] == persona.locale, name
        assert 800 <= persona.viewport_width <= 2560
        assert 600 <= persona.viewport_height <= 1600


def test_persona_for_prefers_account_match():
    settings = Settings()
    personas = load_personas(Path("config"))
    if "us-east-desktop" in personas:
        resolved = settings.persona_for("us-east-desktop", Path("config"))
        assert resolved.name == "us-east-desktop"
    # Unknown account falls back to the first persona, not a crash.
    fallback = settings.persona_for("unknown-account", Path("config"))
    assert fallback.name in personas


def test_proxy_for_missing_config_returns_none(tmp_path):
    settings = Settings()
    assert settings.proxy_for("anyone", tmp_path) is None


def test_mouse_position_tracked_in_python_not_window():
    # The module must not reference the window global anymore.
    import inspect

    from bot_harness.actions import human

    source = inspect.getsource(human)
    assert "__bhMouseX" not in source and "__bhMouseY" not in source
    assert "_mouse_pos" in source


def test_seed_for_account_is_deterministic():
    from bot_harness.actions.human import seed_for_account

    seed_for_account("reddit/gardener")
    import random

    first = [random.random() for _ in range(3)]
    seed_for_account("reddit/gardener")
    assert [random.random() for _ in range(3)] == first
    seed_for_account("reddit/other")
    assert [random.random() for _ in range(3)] != first


def test_init_script_uses_persona_values():
    from bot_harness.browser.driver import _init_script
    from bot_harness.config import Persona

    persona = Persona(name="test", hardware_concurrency=4, device_memory=16,
                       locale="en-GB")
    script = _init_script(persona)
    assert "hardwareConcurrency" in script and "4" in script
    assert "deviceMemory" in script and "16" in script
    assert "en-GB" in script


def test_proxy_kwargs_wireguard_is_noop():
    from bot_harness.browser.driver import _proxy_kwargs

    assert _proxy_kwargs({"type": "wireguard", "tunnel": "wg0"}) == {}
    assert _proxy_kwargs(None) == {}
    assert _proxy_kwargs({"type": "socks5", "server": "127.0.0.1:1080"}) == {
        "server": "127.0.0.1:1080"
    }
