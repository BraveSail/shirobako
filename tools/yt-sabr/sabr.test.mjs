import { expect, test } from 'bun:test';
import { StreamProtectionStatus, UMPPartId, VideoPlaybackAbrRequest } from 'googlevideo/protos';
import { SabrStream } from 'googlevideo/sabr-stream';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { download, mediaURL, overlapMs, selectTracks } from './sabr.mjs';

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
    const token = Buffer.from('fixture-only-secret-token\xff', 'latin1');
    const version = '2.20261210.00.00';
    const requests = [];
    const reply = await download({
      id: 'qs4j3lmp0tQ', duration: 25, url: 'https://r.googlevideo.com/videoplayback?sig=secret',
      formats: [av1, audio], clientName: 2, version, poToken: token.toString('base64url'),
      config: 'AA==', ua: 'fixture', proxy: 'http://user:secret@localhost:1234',
    }, async (_, options) => {
      requests.push(options);
      return new Response('', { status: 403 });
    });
    expect(requests).toHaveLength(1);
    const [options] = requests;
    expect(options.proxy).toBe('http://user:secret@localhost:1234');
    expect(options.method).toBe('POST');
    expect(options.headers.cookie).toBeUndefined();
    expect(options.headers['user-agent']).toBe('fixture');
    const { streamerContext } = VideoPlaybackAbrRequest.decode(options.body);
    expect(streamerContext.clientInfo).toMatchObject({ clientName: 2, clientVersion: version });
    expect([...streamerContext.poToken]).toEqual([...token]);
    expect(reply.sabr_requests).toBe(1);
    expect(JSON.stringify(reply)).not.toContain(token.toString('base64url'));
    expect(reply.kind).toBe('http');
    expect(reply.status).toBe(403);
    expect(JSON.stringify(reply)).not.toContain('secret');
  } finally {
    process.chdir(cwd);
    rmSync(directory, { recursive: true });
  }
});

const state = (video, audio) => ({
  video: { bufferedRangeSummary: { startTimeMs: 3600000, durationMs: video } },
  audio: { bufferedRangeSummary: { startTimeMs: 3601000, durationMs: audio } },
});

test('measure the shared live timeline, ignoring disjoint and incomplete ranges', () => {
  expect(overlapMs(state(16000, 16000))).toBe(15000);
  expect(overlapMs(state(500, 18000))).toBe(0);
  expect(overlapMs({ video: {}, audio: {} })).toBe(0);
});

test('VOD stops on late rejection and reports progress at the status change', async () => {
  const cwd = process.cwd();
  const directory = mkdtempSync(join(tmpdir(), 'sabr-vod-'));
  try {
    process.chdir(directory);
    let stream;
    let calls = 0;
    const reply = await download({
      id: 'q1LivRdY45E', formats: [av1, audio], clientName: 2, version: '2.0', poToken: 'YWJj', config: 'AA==',
      url: 'https://r.googlevideo.com/videoplayback',
    }, async () => {
      calls++;
      if (calls > 2) throw new Error('Unexpected retry');
      const progress = calls === 1 ? 14000 : 60769;
      stream.emit('trackStateUpdate', { ...state(11000, 10000), buffered: progress });
      const payload = StreamProtectionStatus.encode({ status: calls === 1 ? 2 : 3 }).finish();
      // A short UMP part encodes both its type and its length in one byte each.
      return new Response(Uint8Array.of(UMPPartId.STREAM_PROTECTION_STATUS, payload.length, ...payload), {
        headers: { 'content-type': 'application/vnd.yt-ump' },
      });
    }, config => (stream = new SabrStream(config)));
    expect(calls).toBe(2);
    expect(reply).toMatchObject({
      kind: 'rejected', sps_first: 2, sps_last: 3, sps_changes: 1,
      sps_at_ms: 60769, media_ms: 60769, sabr_requests: 2,
    });
  } finally {
    process.chdir(cwd);
    rmSync(directory, { recursive: true });
  }
});

async function liveCapture(mode) {
  const cwd = process.cwd();
  const directory = mkdtempSync(join(tmpdir(), 'sabr-live-'));
  const events = {};
  const controllers = [];
  const track = () => new ReadableStream({ start(c) {
    controllers.push(c);
    c.enqueue(Uint8Array.of(1));
    c.enqueue(Uint8Array.of(2, 3));
  } });
  let options;
  let aborted = false;
  const stream = {
    isLive: true,
    on(name, fn) { events[name] = fn; },
    start(opts) {
      options = opts;
      const videoStream = track();
      const audioStream = track();
      events.trackStateUpdate(state(22000, 14000));
      if (mode === 'reject') events.streamProtectionStatusUpdate({ status: 2 });
      if (mode === 'short') {
        controllers.forEach(c => c.close());
      } else {
        events.trackStateUpdate(state(18000, 16000));
        if (mode === 'reject') events.streamProtectionStatusUpdate({ status: 3 });
        if (mode === 'external') controllers[0].error(new Error('Stream aborted'));
      }
      return { videoStream, audioStream };
    },
    async abort() {
      aborted = true;
      controllers.forEach(c => c.error(new Error('Stream aborted')));
    },
  };
  try {
    process.chdir(directory);
    const result = await download({
      id: 'qs4j3lmp0tQ', liveSeconds: 15, formats: [av1, audio], clientName: 2, version: '2.0', poToken: 'YWJj',
      url: 'https://r.googlevideo.com/videoplayback',
    }, undefined, () => stream);
    expect(options).toMatchObject({ isPostLiveDvr: false, maxRetries: 0 });
    expect(options).not.toHaveProperty('startTimeMs');
    if (mode === 'complete' || mode === 'reject') expect(aborted).toBe(true);
    if (mode === 'complete') {
      for (const file of ['capture.f1.mp4.part', 'capture.f2.m4a.part']) {
        expect([...readFileSync(file)]).toEqual([1, 2, 3]);
      }
    }
    return result;
  } finally {
    process.chdir(cwd);
    rmSync(directory, { recursive: true });
  }
}

test('stop a live capture after both queued tracks drain', async () => {
  expect(await liveCapture('complete')).toMatchObject({ kind: 'ok', overlapMs: 16000, audioOffsetMs: 1000 });
});

test('rejection overrides a pending live completion after both tracks reached the cutoff', async () => {
  expect(await liveCapture('reject')).toMatchObject({
    kind: 'rejected', sps_first: 2, sps_last: 3, sps_changes: 1,
    sps_at_ms: 16000, media_ms: 16000, sabr_requests: 0,
  });
});

test('short audio and a premature abort cannot publish a clip', async () => {
  expect((await liveCapture('short')).kind).toBe('short');
  expect((await liveCapture('external')).kind).toBe('stream');
});

test('a missing MWEB token never starts media requests', async () => {
  const reply = await download({ clientName: 2, version: '2.0', formats: [av1, audio] });
  expect(reply).toMatchObject({ kind: 'po-token', sabr_requests: 0 });
});

const fixtureToken = n => Buffer.from([251, 255, n, ...Buffer.from('fixture-secret-token')]).toString('base64url');

async function playStatuses(responses, renew = fixtureToken) {
  const cwd = process.cwd();
  const dir = mkdtempSync(join(tmpdir(), 'sabr-renew-'));
  const sent = [];
  const events = [];
  let count = 0;
  try {
    process.chdir(dir);
    const result = await download({
      id: 'khwBi-fJ1Wo', formats: [av1, audio], clientName: 2, version: '2.0', poToken: fixtureToken(0),
      config: 'AA==', url: 'https://r.googlevideo.com/videoplayback?sig=secret',
    }, async (_, { body, method }) => {
      const { streamerContext } = VideoPlaybackAbrRequest.decode(body);
      events.push(method);
      sent.push(Buffer.from(streamerContext.poToken).toString('base64url'));
      const statuses = responses[sent.length - 1];
      if (!statuses) throw new Error('unexpected request');
      const bytes = statuses.flatMap(status => {
        const payload = StreamProtectionStatus.encode({ status }).finish();
        return [UMPPartId.STREAM_PROTECTION_STATUS, payload.length, ...payload];
      });
      return new Response(Uint8Array.from(bytes), { headers: { 'content-type': 'application/vnd.yt-ump' } });
    }, undefined, async () => {
      const n = ++count;
      events.push('start');
      await new Promise(resolve => setImmediate(resolve));
      events.push('ready');
      return renew(n);
    });
    const json = JSON.stringify(result);
    expect(json).not.toContain('secret');
    for (let i = 0; i <= count; i++) expect(json).not.toContain(fixtureToken(i));
    return { sent, events, result };
  } finally {
    process.chdir(cwd);
    rmSync(dir, { recursive: true });
  }
}

test('pending waits for each new token before the next POST and acceptance keeps the latest token', async () => {
  const { result, events, sent } = await playStatuses([[2], [2], [1], [3]]);
  expect(events).toEqual(['POST', 'start', 'ready', 'POST', 'start', 'ready', 'POST', 'POST']);
  expect(sent).toEqual([0, 1, 2, 2].map(fixtureToken));
  expect(result).toMatchObject({ kind: 'rejected', sps_first: 2, sps_last: 3, sps_changes: 2, sabr_requests: 4 });
});

test('pending and refusal in the same response never request a new token or replay media', async () => {
  const { result, events } = await playStatuses([[2, 3]]);
  expect(events).toEqual(['POST']);
  expect(result).toMatchObject({ kind: 'rejected', sps_first: 2, sps_last: 3, sps_changes: 1, sabr_requests: 1 });
});

test('only the final pending state of a response can trigger a refresh', async () => {
  const { result, events, sent } = await playStatuses([[2, 1], [2, 2], [3]]);
  expect(events).toEqual(['POST', 'POST', 'start', 'ready', 'POST']);
  expect(sent).toEqual([0, 0, 1].map(fixtureToken));
  expect(result.kind).toBe('rejected');
});

test('failed or empty refresh stops before sending a stale token and hides provider errors', async () => {
  for (const renew of [() => { throw new Error('secret'); }, () => '', () => null]) {
    const { result, events } = await playStatuses([[2]], renew);
    expect(events).toEqual(['POST', 'start', 'ready']);
    expect(result).toMatchObject({ kind: 'po-token', sabr_requests: 1, sps_last: 2 });
  }
});
