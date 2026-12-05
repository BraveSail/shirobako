"""Offline contract for routing ordinary YouTube VOD to the bundled client."""
import asyncio
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from parsehub.errors import DownloadError, DownloadRefused
from parsehub.parsers.parser.youtube import YtbVideoParseResult
from parsehub.provider_api.youtube_video import SabrSource, parse_player_response, select_streams


def result():
    player = json.loads((Path(__file__).parent / 'fixtures/youtube_player_visionos.json').read_text(encoding='utf-8'))
    info = replace(parse_player_response(player), sabr=SabrSource('https://unused.invalid', 'unused', ()))
    selected = replace(select_streams(replace(info, sabr=None)), duration=1)
    return YtbVideoParseResult(info=info, selected=selected, cookie='LOGIN_INFO=fixture-only')


@pytest.fixture
def harness(monkeypatch, tmp_path):
    monkeypatch.setenv('PARSEHUB_YOUTUBE_YTDLP', sys.executable)
    downloads = tmp_path / 'downloads'
    downloads.mkdir()
    commands = []
    original = asyncio.create_subprocess_exec

    async def reject_legacy(*args, **kwargs):
        pytest.fail('enabled ordinary VOD must not take the legacy SABR branch')

    monkeypatch.setattr(YtbVideoParseResult, '_download_via_sabr', reject_legacy)

    def install(script):
        async def route(base, *args, **kwargs):
            if base == sys.executable:
                commands.append((base, *args))
                return await original(base, '-c', script, *args, **kwargs)
            return await original(base, *args, **kwargs)

        monkeypatch.setattr(asyncio, 'create_subprocess_exec', route)

    return downloads, commands, install


def test_accepted_vod_publishes_local_file_with_measured_media(harness, tmp_path):
    downloads, commands, install = harness
    clip = tmp_path / 'known.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=black:s=96x64:r=12',
                    '-f', 'lavfi', '-i', 'sine=frequency=440', '-t', '1', '-c:v', 'mpeg4', '-c:a', 'aac',
                    str(clip)], check=True, capture_output=True)
    install(f'''import sys, shutil
from pathlib import Path
args=sys.argv[1:]
assert '--ignore-config' in args and '--no-plugin-dirs' in args
assert 'fixture-only' not in ' '.join(args)
p=Path(args[args.index('--cookies') + 1]); assert 'fixture-only' in p.read_text()
p=Path(args[args.index('--output') + 1].replace('%(ext)s','mp4'))
shutil.copyfile({str(clip)!r}, p)
''')
    out = asyncio.run(result().download(downloads))
    p = Path(out.media.path)
    assert p.read_bytes() == clip.read_bytes()
    assert (out.media.width, out.media.height, out.media.duration) == (96, 64, 1)
    assert [f for f in downloads.rglob('*') if f.is_file()] == [p]
    assert len(commands) == 1


@pytest.mark.parametrize('diagnostic', ['HTTP Error 403; fixture-only', 'Private video', 'unexpected failure'])
def test_client_denial_does_not_publish_or_try_another_backend(harness, diagnostic):
    downloads, commands, install = harness
    install(f'import sys; sys.stderr.write({diagnostic!r}); sys.exit(1)')
    with pytest.raises(DownloadRefused) as error:
        asyncio.run(result().download(downloads))
    assert 'fixture-only' not in str(error.value)
    assert len(commands) == 1
    assert not [f for f in downloads.rglob('*') if f.is_file()]


def test_truncated_vod_with_intact_header_is_not_a_product(harness, tmp_path):
    downloads, _, install = harness
    clip = tmp_path / 'truncated.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=128x96:r=20',
                    '-f', 'lavfi', '-i', 'sine=frequency=440', '-t', '1', '-c:v', 'mpeg4', '-c:a', 'aac',
                    '-movflags', '+faststart', str(clip)], check=True, capture_output=True)
    assert clip.read_bytes().find(b'moov') < clip.read_bytes().find(b'mdat')
    clip.write_bytes(clip.read_bytes()[:clip.stat().st_size // 2])
    install(f'''import sys, shutil
args=sys.argv[1:]
shutil.copyfile({str(clip)!r}, args[args.index('--output') + 1].replace('%(ext)s','mp4'))
''')
    with pytest.raises(DownloadError, match='不完整'):
        asyncio.run(result().download(downloads))
    assert not [f for f in downloads.rglob('*') if f.is_file()]
