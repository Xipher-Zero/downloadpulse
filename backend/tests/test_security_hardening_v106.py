import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from providers.alldebrid.client import AllDebridService
from providers.alldebrid.translation import native_members
from services.network_safety import validate_provider_download_url
from postprocessors.archive.extractor import (
    _extract_7z_to,
    _extract_rar_to,
    _preflight_7z,
    _seven_zip_type_switches,
)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/download/file.bin?token=opaque",
        "http://downloads.example.net:8080/file.bin",
        "https://8.8.8.8/file.bin",
    ],
)
def test_provider_download_url_accepts_public_http_targets(url):
    assert validate_provider_download_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/file.bin",
        "http://localhost/file.bin",
        "http://service.local/file.bin",
        "http://127.0.0.1/file.bin",
        "http://10.0.0.1/file.bin",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/file.bin",
        "http://2130706433/file.bin",
        "https://user:pass@example.com/file.bin",
    ],
)
def test_provider_download_url_rejects_local_or_unsafe_targets(url):
    with pytest.raises(Exception):
        validate_provider_download_url(url)


@pytest.mark.asyncio
async def test_unlock_link_validates_immediate_provider_target():
    service = AllDebridService("test-key")
    service._post = AsyncMock(return_value={"link": "http://127.0.0.1/private"})

    with pytest.raises(Exception, match="non-public"):
        await service.unlock_link("https://host.example/source")


@pytest.mark.asyncio
async def test_unlock_link_validates_delayed_provider_target():
    service = AllDebridService("test-key")
    service._post = AsyncMock(
        side_effect=[
            {"delayed": "job-42", "filename": "archive.zip"},
            {"status": 2, "link": "http://169.254.169.254/metadata"},
        ]
    )

    with patch("providers.alldebrid.client.asyncio.sleep", new=AsyncMock()):
        with pytest.raises(Exception, match="non-public"):
            await service.unlock_link("https://host.example/source")


def test_magnet_file_capability_is_validated_before_materialization():
    # The one AllDebrid native-tree interpreter validates every provider-issued
    # download capability on the executable surface.
    with pytest.raises(Exception, match="non-public"):
        native_members(
            [{"n": "payload.bin", "s": 1, "l": "http://127.0.0.1/payload"}], require_link=True,
        )


def test_7zip_type_switches_pin_plain_7z_and_magic_validate_rar(tmp_path):
    assert _seven_zip_type_switches(Path("payload.7z")) == ["-t7z"]

    rar5 = tmp_path / "payload.rar"
    rar5.write_bytes(b"Rar!\x1a\x07\x01\x00" + b"payload")
    assert _seven_zip_type_switches(rar5) == ["-trar5"]

    rar4 = tmp_path / "payload.r00"
    rar4.write_bytes(b"Rar!\x1a\x07\x00" + b"payload")
    assert _seven_zip_type_switches(rar4) == ["-trar"]


def test_7zip_is_never_given_a_composite_archive():
    # tar.zst/tzst/tar.lzma are decoded by their exact codec, then the
    # validated TAR path: no 7-Zip parser selection exists for them.
    for name in ("payload.tar.zst", "payload.tzst", "payload.tar.lzma"):
        with pytest.raises(ValueError, match="Unsupported 7-Zip input format"):
            _seven_zip_type_switches(Path(name))


def test_7zip_preflight_uses_same_strict_parser_policy():
    with patch("postprocessors.archive.extractor._list_7z", return_value=(0, "")) as list_7z:
        _preflight_7z(Path("payload.7z"), "7z", [""])

    command = list_7z.call_args.args[0]
    assert "-t7z" in command
    assert "-t*:r" not in command


def test_7zip_extract_uses_strict_7z_parser(tmp_path):
    with patch("postprocessors.archive.extractor._seven_zip_binary", return_value="/opt/7z"), patch(
        "postprocessors.archive.extractor._preflight_7z"
    ), patch("postprocessors.archive.extractor._run_tool", return_value=(0, "")) as run_tool:
        _extract_7z_to(Path("payload.7z"), tmp_path)

    command = run_tool.call_args.args[0]
    assert "-t7z" in command
    assert command[0] == "/opt/7z"


@pytest.mark.parametrize("magic,switch", [
    (b"Rar!\x1a\x07\x01\x00", "-trar5"),
    (b"Rar!\x1a\x07\x00", "-trar"),
])
def test_rar_extract_pins_the_parser_of_the_verified_rar_version(tmp_path, magic, switch):
    archive = tmp_path / "payload.rar"
    archive.write_bytes(magic + b"payload")
    stage = tmp_path / "stage"
    stage.mkdir()

    with patch("postprocessors.archive.extractor._seven_zip_binary", return_value="/opt/7z"), patch(
        "postprocessors.archive.extractor._preflight_7z"
    ) as preflight, patch("postprocessors.archive.extractor._run_tool", return_value=(0, "")) as run_tool:
        _extract_rar_to(archive, stage)

    command = run_tool.call_args.args[0]
    assert [arg for arg in command if arg.startswith("-t")] == [switch]
    assert str(archive) in command
    # 7-Zip writes into its working directory, the staging directory; no
    # ``-o`` path that 7-Zip could rewrite (``*`` -> archive name) is given.
    assert run_tool.call_args.kwargs["cwd"] == stage
    assert [arg for arg in command if arg.startswith("-o")] == ["-o."]
    preflight.assert_called_once()


def test_7zip_output_is_utf8_on_every_platform_for_listing_and_extraction(tmp_path):
    # X1b: on Windows 7-Zip's console output defaults to the OEM code page, and
    # the listing is read as UTF-8: a non-ASCII member or folder name failed.
    with patch("postprocessors.archive.extractor._list_7z", return_value=(0, "")) as list_7z:
        _preflight_7z(Path("payload.7z"), "7z", [""])
    assert "-sccUTF-8" in list_7z.call_args.args[0]

    with patch("postprocessors.archive.extractor._seven_zip_binary", return_value="/opt/7z"), patch(
        "postprocessors.archive.extractor._preflight_7z"
    ), patch("postprocessors.archive.extractor._run_tool", return_value=(0, "")) as run_tool:
        _extract_7z_to(Path("payload.7z"), tmp_path)
    assert "-sccUTF-8" in run_tool.call_args.args[0]


def test_archive_tools_never_read_the_backends_stdin(tmp_path):
    # X1b: 7-Zip asks for a password on stdin when an encrypted archive is
    # tried without one. A tool that reads stdin must get end-of-file at once,
    # even while the backend's own stdin is open and silent (a pipe).
    import subprocess
    import sys
    import textwrap

    tool = tmp_path / "reads_stdin.py"
    tool.write_text("import sys\nsys.stdin.read()\nprint('----------')\nprint()\nsys.exit(2)\n")
    archive = tmp_path / "payload.7z"
    archive.write_bytes(b"7z")
    backend = Path(__file__).resolve().parents[1]
    child = textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {str(backend)!r})
        from pathlib import Path
        from postprocessors.archive.extractor import _list_7z, _run_tool
        cmd = [sys.executable, {str(tool)!r}]
        assert _run_tool(cmd, timeout=60)[0] == 2
        assert _list_7z(cmd, Path({str(archive)!r}), timeout=60)[0] == 2
        print("done")
    """)
    process = subprocess.Popen([sys.executable, "-c", child], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        assert process.wait(timeout=30) == 0, process.stdout.read()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdin.close()
