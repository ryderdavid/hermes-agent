"""A mock's target platforms (openspec mock-studio MS4a, tasks 2.12), over fixture projects: what the project
builds counts, template folders nobody builds do not, an empty folder gets all four, and the model may only
repeat or narrow what the owner or the project named."""

import pytest

from ui_surfaces import mock_targets


def _write(root, files: dict):
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


@pytest.fixture
def flutter_android_fork(tmp_path):
    """A Flutter fork with the template's ios/ and macos/ folders, whose CI builds only the Android app."""
    root = _write(tmp_path / "fork", {
        "pubspec.yaml": "name: hermes\ndependencies:\n  flutter:\n    sdk: flutter\n",
        "android/app/src/main/AndroidManifest.xml": "<manifest/>", "ios/Runner/Info.plist": "<plist/>",
        "macos/Runner/Info.plist": "<plist/>", "web/index.html": "<html></html>",
        ".github/workflows/release.yml": "jobs:\n  apk:\n    steps:\n      - run: flutter build apk --release\n",
        "scripts/build.sh": "flutter build appbundle\n"})
    return root


def test_an_android_only_flutter_fork_targets_android_alone(flutter_android_fork):
    assert mock_targets.project_targets(flutter_android_fork) == mock_targets.Targets(["android-m3e"], "inferred")


def test_a_swiftpm_app_with_ios_and_macos(tmp_path):
    root = _write(tmp_path / "swift", {"Package.swift": "let package = Package(name: \"Astro\", platforms: "
                                                         "[.iOS(.v17), .macOS(.v14)])\n"})
    assert mock_targets.inferred(root) == ["ios-26", "macos-26"]


def test_an_xcode_project_reads_its_sdk(tmp_path):
    root = _write(tmp_path / "xc", {"App.xcodeproj/project.pbxproj": "SDKROOT = iphoneos;\n"})
    assert mock_targets.inferred(root) == ["ios-26"]


def test_a_vite_web_app(tmp_path):
    root = _write(tmp_path / "web", {"package.json": '{"devDependencies": {"vite": "^5.4.0"}}', "index.html": "<html/>"})
    assert mock_targets.project_targets(root) == mock_targets.Targets(["web-saas"], "inferred")


def test_an_empty_folder_gets_all_four(tmp_path):
    assert mock_targets.project_targets(tmp_path) == mock_targets.Targets(list(mock_targets.ALL), "default")
    assert mock_targets.project_targets(None).source == "default"
    assert mock_targets.project_targets(tmp_path / "missing").source == "default"


def test_the_projects_declaration_wins_over_inference(flutter_android_fork):
    _write(flutter_android_fork, {"openspec/config.yaml": "schema: spec-driven\nmock_targets: [android-m3e, web-saas]\n"})
    assert mock_targets.project_targets(flutter_android_fork) == mock_targets.Targets(["android-m3e", "web-saas"], "project")


def test_the_model_may_repeat_or_narrow_but_never_add(flutter_android_fork):
    assert mock_targets.resolve(["android-m3e"], flutter_android_fork).source == "owner"
    with pytest.raises(mock_targets.TargetsRefused) as caught:
        mock_targets.resolve(["android-m3e", "ios-26"], flutter_android_fork)
    assert caught.value.allowed == ["android-m3e"] and "ios-26" in caught.value.message
    for bad in ([], ["watchos-11"], "android-m3e"):
        with pytest.raises(mock_targets.TargetsRefused):
            mock_targets.resolve(bad, flutter_android_fork)


def test_a_platform_the_owner_named_in_this_chat_may_be_passed(flutter_android_fork):
    chosen = mock_targets.resolve(["web-saas"], flutter_android_fork, ["mock the settings page", "this one is a web app"])
    assert chosen == mock_targets.Targets(["web-saas"], "owner")
    assert "macos-26" not in mock_targets.owner_named(["the Mac Studio runs it"])  # a host name is no platform


def test_without_targets_the_project_decides(flutter_android_fork):
    assert mock_targets.resolve(None, flutter_android_fork) == mock_targets.Targets(["android-m3e"], "inferred")
    assert mock_targets.resolve(None, flutter_android_fork).describe() == \
        "targets: android-m3e, from the project's build files"
