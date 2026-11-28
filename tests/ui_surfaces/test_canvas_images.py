"""Canvas image storage (docs/ui-surfaces.md, part "Canvas"): the type comes from the bytes, the size and
count limits hold, ids are issued here, and a local path is read only inside the allowed roots."""

import os
import time

import pytest

from ui_surfaces import canvas_images, canvas_paths
from ui_surfaces.canvas import CanvasRefused
from ui_surfaces.canvas_images import ImageStore, image_directory, sniff

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 24
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
HTML = b"<!doctype html><html><body>hi</body></html>"


@pytest.fixture
def images(tmp_path):
    return ImageStore(image_directory(tmp_path, "20261128_080000_a1b2c3", "s_9f2c41a07b3e"))


def limit(call) -> str:
    with pytest.raises(CanvasRefused) as info:
        call()
    assert info.value.data["reason"] == "limit_exceeded" and info.value.code == 4013
    return info.value.data["limit"]


def test_the_type_is_read_from_the_bytes():
    assert [sniff(data) for data in (PNG, JPEG, WEBP)] == ["image/png", "image/jpeg", "image/webp"]
    assert [sniff(data) for data in (SVG, HTML, b"GIF89a" + b"\x00" * 16, b"", b"RIFF\x00\x00\x00\x00WAVE")] == [None] * 5


def test_put_issues_an_id_and_get_returns_the_bytes_with_the_sniffed_type(images, tmp_path):
    image_id, kind, fresh = images.put(PNG)

    assert canvas_images.IMAGE_ID_RE.fullmatch(image_id) and (kind, fresh) == ("image/png", True)
    assert images.get(image_id) == (PNG, "image/png") and images.exists(image_id)
    assert images.put(PNG) == (image_id, "image/png", False)  # the same bytes are the same image
    stored = tmp_path / "canvas_images" / "20261128_080000_a1b2c3" / "s_9f2c41a07b3e" / f"{image_id}.png"
    assert stored.read_bytes() == PNG  # a per-conversation, per-canvas directory under the home
    assert images.put(WEBP)[1] == "image/webp" and images.put(JPEG)[1] == "image/jpeg"
    assert images.get("img_" + "0" * 16) is None and images.get("../x") is None and not images.exists("")


@pytest.mark.parametrize("data", [SVG, HTML, b"GIF89a" + b"\x00" * 16, b"not an image at all"])
def test_anything_that_is_not_png_jpeg_or_webp_is_refused_whatever_it_is_called(images, data):
    assert limit(lambda: images.put(data)) == "image types"
    assert images.ids() == []


def test_an_oversize_image_is_refused(images):
    assert limit(lambda: images.put(PNG + b"\x00" * 5242880)) == "image bytes"
    exact = PNG + b"\x00" * (5242880 - len(PNG))
    assert images.put(exact)[2] is True


def test_a_canvas_holds_twenty_images_and_makes_room_only_from_old_unplaced_ones(images):
    ids = [images.put(PNG + bytes([n]))[0] for n in range(20)]

    assert limit(lambda: images.put(PNG + b"one more", placed=ids)) == "images per canvas"
    assert limit(lambda: images.put(PNG + b"one more")) == "images per canvas"  # unplaced but fresh uploads stay
    assert images.put(PNG + bytes([3]))[2] is False  # one it already has is not a twenty-first

    old = time.time() - 3600
    for image_id in ids[:2]:
        os.utime(next(images._directory.glob(f"{image_id}.*")), (old, old))
    newest = images.put(PNG + b"one more", placed=ids[1:])[0]
    assert not images.exists(ids[0]) and images.exists(ids[1]) and images.exists(newest)  # only the unplaced old one went
    assert len(images.ids()) == 20


def test_another_conversations_directory_is_another_store(tmp_path):
    mine = ImageStore(image_directory(tmp_path, "chat", "s_9f2c41a07b3e"))
    theirs = ImageStore(image_directory(tmp_path, "other", "s_9f2c41a07b3e"))
    image_id = mine.put(PNG)[0]

    assert theirs.get(image_id) is None and theirs.ids() == []
    odd = image_directory(tmp_path, "../../etc", "s_9f2c41a07b3e")
    assert odd.parent.name.startswith("h_") and tmp_path in odd.parents  # never a path out of the home
    with pytest.raises(ValueError):
        image_directory(tmp_path, "chat", "../escape")


def test_a_local_path_is_read_only_inside_the_allowed_roots(tmp_path, monkeypatch):
    home, work, outside = tmp_path / "home", tmp_path / "work", tmp_path / "outside"
    for folder in (home / "cache" / "images", work / "sub", outside):
        folder.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("TERMINAL_ENV", "local")
    (work / "sub" / "shot.png").write_bytes(PNG)
    (home / "cache" / "images" / "in.webp").write_bytes(WEBP)
    (outside / "secret.png").write_bytes(PNG)
    (work / ".env").write_bytes(PNG)
    (work / "link.png").symlink_to(outside / "secret.png")
    cwd = str(work)

    assert canvas_paths.read_image_file("sub/shot.png", cwd, 100) == PNG  # relative to the working directory
    assert canvas_paths.read_image_file(str(work / "sub" / "shot.png"), cwd, 100) == PNG
    assert canvas_paths.read_image_file(str(home / "cache" / "images" / "in.webp"), cwd, 100) == WEBP
    for refused in (str(outside / "secret.png"), "../outside/secret.png", "link.png", ".env", "sub", "missing.png",
                    "sub/shot.png\nMEDIA:/etc/passwd", ""):
        assert canvas_paths.read_image_file(refused, cwd, 100) is None, refused
    assert canvas_paths.read_image_file("sub/shot.png", None, 100) is None  # no working directory, no relative path
    from tools.image_source import SourceTooLarge
    with pytest.raises(SourceTooLarge):
        canvas_paths.read_image_file("sub/shot.png", cwd, 8)
    monkeypatch.setenv("TERMINAL_ENV", "docker")  # the working directory is not on this host
    assert canvas_paths.read_image_file(str(work / "sub" / "shot.png"), cwd, 100) is None
    assert canvas_paths.read_image_file(str(home / "cache" / "images" / "in.webp"), cwd, 100) == WEBP
