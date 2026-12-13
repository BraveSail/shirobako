import { expect, test } from 'bun:test';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { download, mediaURL, selectTracks } from './sabr.mjs';

const video = (itag, codec, qualityLabel, height = 1080) => ({
  itag, qualityLabel, height, mimeType: `video/mp4; codecs="${codec}"`, lastModified: '1',
});
const av1 = video(399, 'av01', '1080p');
const avc = video(137, 'avc1', '1080p');
const audio = { itag: 140, mimeType: 'audio/mp4; codecs="mp4a"', audioQuality: 'AUDIO_QUALITY_MEDIUM' };

test('prefer resolution, then AV1, and use the advertised tier for portrait video', () => {
  expect(selectTracks([audio, avc, av1])[0].itag).toBe(399);
  expect(selectTracks([audio, avc, video(398, 'av01', '720p')])[0].itag).toBe(137);
  expect(selectTracks([audio, video(400, 'av01', '1440p')])).toBeNull();
  expect(selectTracks([audio, video(399, 'av01', '1080p', 1920)])[0].height).toBe(1920);
  expect(selectTracks([av1])).toBeNull();
});

test('only accept HTTPS media endpoints, including on SABR redirects', () => {
  for (const url of ['http://r.googlevideo.com/videoplayback', 'https://r.googlevideo.com.invalid/videoplayback',
    'https://r.googlevideo.com/other', 'https://user@r.googlevideo.com/videoplayback']) {
    expect(() => mediaURL(url)).toThrow();
  }
});

test('real googlevideo surfaces a terminal 403 once without the signed URL', async () => {
  const cwd = process.cwd();
  const directory = mkdtempSync(join(tmpdir(), 'sabr-test-'));
  try {
    process.chdir(directory);
    let calls = 0;
    const reply = await download({
      id: 'qs4j3lmp0tQ', duration: 25, url: 'https://r.googlevideo.com/videoplayback?sig=secret',
      formats: [av1, audio], version: '2.0', config: 'AA==', ua: 'fixture',
    }, async (_, options) => {
      calls++;
      expect(options.method).toBe('POST');
      expect(options.headers.cookie).toBeUndefined();
      return new Response('', { status: 403 });
    });
    expect(calls).toBe(1);
    expect(reply.kind).toBe('http');
    expect(reply.status).toBe(403);
    expect(JSON.stringify(reply)).not.toContain('secret');
  } finally {
    process.chdir(cwd);
    rmSync(directory, { recursive: true });
  }
});
