import { SabrStream } from 'googlevideo/sabr-stream';
import { buildSabrFormat, EnabledTrackTypes } from 'googlevideo/utils';
import { closeSync, openSync, writeFileSync, writeSync } from 'node:fs';

const tier = f => Number.parseInt(f.qualityLabel, 10) || f.height || 0;
const rank = f => f.mimeType.includes('av01') ? 2 : /vp0?9/.test(f.mimeType) ? 1 : 0;

export function selectTracks(formats) {
  const video = formats.filter(f => f.mimeType?.startsWith('video/') && tier(f) > 0 && tier(f) <= 1080)
    .sort((a, b) => tier(b) - tier(a) || rank(b) - rank(a) || b.bitrate - a.bitrate)[0];
  const audio = formats.filter(f => f.mimeType?.startsWith('audio/'))
    .sort((a, b) => Number(!!b.audioTrack?.audioIsDefault) - Number(!!a.audioTrack?.audioIsDefault)
      || Number(!!a.xtags) - Number(!!b.xtags) || b.bitrate - a.bitrate)[0];
  return video && audio ? [buildSabrFormat(video), buildSabrFormat(audio)] : null;
}

export function mediaURL(url) {
  const u = new URL(url);
  if (u.protocol !== 'https:' || u.username || u.password || u.port ||
      !u.hostname.endsWith('.googlevideo.com') || u.pathname !== '/videoplayback') {
    throw new Error('Invalid SABR media endpoint');
  }
  return u;
}

async function save(track, path) {
  const fd = openSync(path, 'wx', 0o600);
  let bytes = 0;
  try {
    for await (const chunk of track) {
      for (let pos = 0; pos < chunk.length;) {
        const n = writeSync(fd, chunk, pos, chunk.length - pos);
        if (!n) throw new Error('Short write');
        pos += n;
        bytes += n;
      }
    }
  } finally {
    closeSync(fd);
  }
  return bytes;
}

export async function download(input, request = fetch) {
  const tracks = selectTracks(input.formats);
  if (!tracks) return { kind: 'no-tracks' };
  const [video, audio] = tracks;
  if (video.contentLength && audio.contentLength) {
    writeFileSync('expected-bytes', String(video.contentLength + audio.contentLength));
  }
  let failure;
  let started;
  const ms = () => Math.round(performance.now() - started);
  const stream = new SabrStream({
    videoId: input.id,
    serverAbrStreamingUrl: mediaURL(input.url).href,
    videoPlaybackUstreamerConfig: input.config,
    formats: tracks,
    clientInfo: { clientName: 1, clientVersion: input.version },
    async fetchFunction(url, options) {
      started = performance.now();
      try {
        const res = await request(mediaURL(url), { ...options, redirect: 'error',
          headers: { ...options.headers, 'user-agent': input.ua } });
        if (!res.ok) failure = { kind: 'http', status: res.status, ms: ms() };
        return res;
      } catch (e) {
        failure = { kind: ['TimeoutError', 'AbortError'].includes(e.name) ? 'timeout' : 'network', ms: ms() };
        throw e;
      }
    },
  });
  stream.on('streamProtectionStatusUpdate', ({ status }) => {
    if (status === 3) {
      failure = { kind: 'rejected', ms: ms() };
      void stream.abort().catch(() => {});
    }
  });
  stream.on('error', () => { failure ??= { kind: 'stream', ms: ms() }; });
  try {
    const { videoStream, audioStream } = stream.start({
      videoFormat: video, audioFormat: audio, durationMs: input.duration * 1000,
      enabledTrackTypes: EnabledTrackTypes.VIDEO_AND_AUDIO, maxRetries: 0,
    });
    const sizes = await Promise.all([
      save(videoStream, 'capture.f1.mp4.part'), save(audioStream, 'capture.f2.m4a.part'),
    ]);
    if (failure) return failure;
    if (sizes.some(n => !n)) return { kind: 'empty' };
    return { kind: 'ok', video: video.itag, audio: audio.itag };
  } catch {
    await stream.abort().catch(() => {});
    return failure ?? { kind: 'stream' };
  }
}

if (import.meta.main) {
  let result;
  try {
    result = await download(await Bun.stdin.json());
  } catch {
    result = { kind: 'invalid' };
  }
  // No URLs, player responses, credentials or raw library errors leave this process.
  writeSync(1, JSON.stringify(result) + '\n');
  process.exit(result.kind === 'ok' ? 0 : 1);
}
