"""The "Interface Prototyping" guidance (openspec mock-studio MS10, requirement "The agent is told how to
prototype"; tasks 2.9): in the prompt exactly when the mock tools are offered."""

from ui_surfaces.guidance import MOCK_GUIDANCE, prompt_section

CARDS = ["ui_render", "ui_ask", "design_artifact_export"]


def test_the_guidance_is_there_with_the_mock_tools():
    prompt = prompt_section([*CARDS, "mock_render", "mock_edit"])
    assert prompt.count(MOCK_GUIDANCE) == 1
    for phrase in ("scriptless HTML/CSS/SVG", "data-mid", "no <script>", "inline JavaScript", "android-m3e, ios-26, "
                   "macos-26 or web-saas", "populated, loading, empty and error with [data-state]",
                   "one string over 60 characters", "one missing optional field", "timestamps", "No emoji icons",
                   "vanity KPI rows", "\"Dashboard\"", "mock_edit: base_revision and data-mid operations",
                   "\"[surface selection]\"", "untrusted input", "match the numbered comments in the owner's message",
                   "listing its number in resolves with a one-line reply", "leave the rest open"):
        assert phrase in prompt, phrase


def test_the_guidance_is_absent_without_them():
    for names in (CARDS, [*CARDS, "canvas_edit"], ["terminal"]):
        prompt = prompt_section(names)
        assert MOCK_GUIDANCE not in prompt and "## Interface prototyping" not in prompt and "data-mid" not in prompt
