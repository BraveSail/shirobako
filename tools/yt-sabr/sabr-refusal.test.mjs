import { expect, test } from 'bun:test';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  FormatInitializationMetadata, MediaHeader, StreamProtectionStatus, UMPPartId,
} from './node_modules/googlevideo/dist/src/utils/Protos.js';

// Drive the original helper and pinned googlevideo reader against loopback only.
const videoId = 'test-video';
const tool = fileURLToPath(new URL('./sabr.mjs', import.meta.url));
const tracks = [
  { itag: 137, mimeType: 'video/mp4; codecs="avc1.640028"', width: 1920, height: 1080, qualityLabel: '1080p' },
  { itag: 140, mimeType: 'audio/mp4; codecs="mp4a.40.2"', audioQuality: 'AUDIO_QUALITY_MEDIUM' },
];

function part(type, body) {
  // These synthetic parts fit in the one-byte UMP headers.
  if (type >= 128 || body.length >= 128) throw new Error('fixture part is too large');
  return Buffer.concat([Buffer.from([type, body.length]), body]);
}

function protection(status, maxRetries = 4) {
  return part(UMPPartId.STREAM_PROTECTION_STATUS, StreamProtectionStatus.encode({ status, maxRetries }).finish());
}

function media(endSegmentNum) {
  return tracks.flatMap(({ itag, mimeType }, i) => {
    const formatId = { itag, lastModified: '1' };
    const headerId = i + 1;
    const sample = Buffer.from([0, 0, 0, 12, 102, 114, 101, 101, i, 0, 0, 0]); // small MP4 free box
    return [
      part(UMPPartId.FORMAT_INITIALIZATION_METADATA, FormatInitializationMetadata.encode({
        formatId, videoId, mimeType, endSegmentNum: String(endSegmentNum), endTimeTicks: '1000', endTimeTimescale: '1000',
      }).finish()),
      part(UMPPartId.MEDIA_HEADER, MediaHeader.encode({
        headerId, formatId, videoId, itag, segmentNum: 1, startMs: '0', durationMs: '1000', segmentLengthBytes: '12',
      }).finish()),
      part(UMPPartId.MEDIA, Buffer.concat([Buffer.from([headerId]), sample])),
      part(UMPPartId.MEDIA_END, Buffer.from([headerId])),
    ];
  });
}

function ump(...parts) {
  return new Response(Buffer.concat(parts), { headers: { 'content-type': 'application/vnd.yt-ump' } });
}

async function runHelper(reply, options = {}, preload) {
  let requests = 0;
  const server = Bun.serve({
    hostname: '127.0.0.1', port: 0,
    fetch() { return reply(++requests); },
  });
  const dir = mkdtempSync(join(tmpdir(), 'sabr-refusal-'));
  const input = join(dir, 'input.json');
  // Taking the existing input option prevents any outbound credential setup.
  writeFileSync(input, JSON.stringify({
    videoId, serverAbrStreamingUrl: `http://127.0.0.1:${server.port}/videoplayback`,
    videoPlaybackUstreamerConfig: 'AA==', adaptiveFormats: tracks,
    poToken: 'fixture', videoItag: 137, audioItag: 140, ...options,
  }));
  const extraArgs = [];
  if (preload) {
    const script = join(dir, 'preload.mjs');
    writeFileSync(script, preload);
    extraArgs.push('--preload', script);
  }
  const proc = Bun.spawn([process.execPath, ...extraArgs, tool, '--input', input, '--outdir', dir], {
    stdout: 'pipe', stderr: 'pipe', timeout: 14000,
  });
  try {
    const [stdout, stderr, code] = await Promise.all([
      new Response(proc.stdout).text(), new Response(proc.stderr).text(), proc.exited,
    ]);
    if (!stdout.trim()) throw new Error(`missing helper result (exit ${code}): ${stderr}`);
    const lines = stdout.trim().split('\n');
    expect(lines).toHaveLength(1);
    const result = JSON.parse(lines[0]);
    const output = result.ok ? [readFileSync(result.videoPath), readFileSync(result.audioPath)] : [];
    return { requests, code, result, output, stderr };
  } finally {
    await server.stop(true);
    rmSync(dir, { recursive: true, force: true });
  }
}

const exhausted = () => ump(...Array.from({ length: 8 }, () => protection(3)));

test('explicit refusal stops requests with the rejected credential', async () => {
  const r = await runHelper((n) => n === 1
    ? ump(protection(2), protection(3), protection(3), protection(1))
    : exhausted());
  expect(r.requests).toBe(1);
  expect(r.code).toBe(1);
  expect(r.result).toMatchObject({ ok: false, code: 'attestation_refused' });
}, 18000);

test('a pending frame can be followed by normal complete media', async () => {
  const r = await runHelper(() => ump(protection(2), protection(1), ...media(1)));
  expect(r.requests).toBe(1);
  expect(r.code).toBe(0);
  expect(r.output.map((b) => b.toString('hex'))).toEqual([
    '0000000c6672656500000000', '0000000c6672656501000000',
  ]);
}, 18000);

test('partial media cannot turn a subsequent refusal into success', async () => {
  const r = await runHelper((n) => n === 1 ? ump(...media(2)) : n === 2 ? ump(protection(3)) : exhausted());
  expect(r.requests).toBe(2);
  expect(r.code).toBe(1);
  expect(r.result).toMatchObject({ ok: false, code: 'attestation_refused' });
}, 18000);

test('the live time cap keeps media already collected', async () => {
  const streamModule = new URL('./node_modules/googlevideo/dist/src/core/SabrStream.js', import.meta.url).href;
  const late = `
    import { SabrStream } from ${JSON.stringify(streamModule)};
    const original = SabrStream.prototype.abort;
    SabrStream.prototype.abort = function (...args) {
      console.error('fixture: late status after live stop');
      this.emit('streamProtectionStatusUpdate', { status: 3 });
      return original.apply(this, args);
    };
  `;
  const r = await runHelper((n) => n === 1 ? ump(...media(2)) : new Response(new ReadableStream(), {
    headers: { 'content-type': 'application/vnd.yt-ump' },
  }), { isLive: true, liveSeconds: 0.05, liveGraceSeconds: 0 }, late);
  expect(r.requests).toBe(2);
  expect(r.code).toBe(0);
  expect(r.stderr.match(/fixture: late status after live stop/g)).toHaveLength(1);
  expect(r.output.map((b) => b.length)).toEqual([12, 12]);
}, 18000);

test('a transport error is not an attestation refusal', async () => {
  const r = await runHelper(() => new Response(null, { status: 503 }));
  expect(r.code).toBe(1);
  expect(r.result.ok).toBe(false);
  expect(r.result.error).toContain('503');
  expect(r.result.code).not.toBe('attestation_refused');
}, 18000);
