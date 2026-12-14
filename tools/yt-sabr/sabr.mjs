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

// The broadcast timestamps refer to the full live timeline, not time since the
// worker started. Count only the intersection of the two completed ranges.
export function overlapMs({ video, audio }) {
  const v = video.bufferedRangeSummary;
  const a = audio.bufferedRangeSummary;
  if (!v || !a) return 0;
  const start = Math.max(v.startTimeMs, a.startTimeMs);
  const end = Math.min(v.startTimeMs + v.durationMs, a.startTimeMs + a.durationMs);
  return Number.isFinite(end - start) ? Math.max(0, Math.floor(end - start)) : 0;
}

async function save(track, path, stopped) {
  const fd = openSync(path, 'wx', 0o600);
  let bytes = 0;
  try {
    const reader = track.getReader();
    for (;;) {
      let packet;
      try {
        packet = await reader.read();
      } catch (e) {
        // googlevideo errors both readers even on an intentional live stop.
        if (stopped() && (e?.message ?? e) === 'Stream aborted') break;
        throw e;
      }
      if (packet.done) break;
      const chunk = packet.value;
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

function networkError(e, fallback) {
  const names = ['TimeoutError', 'AbortError', 'ECONNRESET', 'ETIMEDOUT',
    'ConnectionRefused', 'ConnectionClosed', 'SocketError'];
  return names.find(name => e?.name === name || e?.code === name) ?? fallback;
}

export async function download(input, request = fetch, createStream = config => new SabrStream(config)) {
  const metrics = { sabr_requests: 0, sps_changes: 0, media_ms: 0 };
  const result = await transfer(input, request, createStream, metrics);
  return { ...result, ...metrics };
}

async function transfer(input, request, createStream, metrics) {
  if (input.clientName !== 2 || !input.version || !input.poToken) return { kind: 'po-token' };
  const live = input.liveSeconds === 15;
  const tracks = selectTracks(input.formats);
  if (!tracks) return { kind: 'no-tracks' };
  const [video, audio] = tracks;
  let failure, stopTask;
  let complete = false;
  let overlap = 0;
  let videoStartMs, audioStartMs;
  let started = performance.now();
  const ms = () => Math.round(performance.now() - started);
  const stream = createStream({
    videoId: input.id,
    // A single, full GVS token bound to the same MWEB response and video.
    poToken: input.poToken,
    serverAbrStreamingUrl: mediaURL(input.url).href,
    videoPlaybackUstreamerConfig: input.config,
    formats: tracks,
    clientInfo: { clientName: input.clientName, clientVersion: input.version },
    async fetchFunction(url, options) {
      started = performance.now();
      try {
        const endpoint = mediaURL(url);
        // The parent can still identify the last request if its total deadline fires first.
        metrics.sabr_requests++;
        writeFileSync('sabr-request', '');
        const res = await request(endpoint, { ...options, redirect: 'error',
          ...(input.proxy ? { proxy: input.proxy } : {}),
          headers: { ...options.headers, 'user-agent': input.ua } });
        if (!res.ok) failure ??= { kind: 'http', status: res.status, ms: ms() };
        return res;
      } catch (e) {
        if (!complete || !options.signal?.aborted) {
          failure ??= { kind: 'network', error: networkError(e, 'TransportError'), ms: ms() };
        }
        throw e;
      }
    },
  });
  if (stream.isLive !== live) return { kind: 'mismatch' };
  if (live) {
    stream.on('trackStateUpdate', tracks => {
      // The files start at the first completed segments, even if the buffer later slides.
      videoStartMs ??= tracks.video.bufferedRangeSummary?.startTimeMs;
      audioStartMs ??= tracks.audio.bufferedRangeSummary?.startTimeMs;
      overlap = overlapMs(tracks);
      metrics.media_ms = Math.max(metrics.media_ms, overlap);
      if (overlap < 16000 || stopTask || complete || failure) return;
      // MEDIA_END enqueues the last segment immediately before this event.
      // Let both reader promises drain to disk before abort clears their queues.
      stopTask = setImmediate(() => {
        stopTask = undefined;
        if (failure || overlap < 16000) return;
        complete = true;
        void stream.abort().catch(() => {});
      });
    });
  } else {
    if (video.contentLength > 0 && audio.contentLength > 0) {
      writeFileSync('expected-bytes', String(video.contentLength + audio.contentLength));
    }
    stream.on('trackStateUpdate', tracks => {
      // The rolling buffer drops old segments. Use the shared end on the VOD timeline.
      if (Number.isFinite(tracks.buffered)) metrics.media_ms = Math.max(metrics.media_ms, Math.floor(tracks.buffered));
    });
  }
  stream.on('streamProtectionStatusUpdate', ({ status }) => {
    if (![1, 2, 3].includes(status)) return;
    metrics.sps_first ??= status;
    if (metrics.sps_last !== status) {
      if (metrics.sps_last) metrics.sps_changes++;
      metrics.sps_last = status;
      metrics.sps_at_ms = metrics.media_ms;
    }
    if (status === 3) {
      failure = { kind: 'rejected', ms: ms() };
      void stream.abort().catch(() => {});
    }
  });
  stream.on('error', e => {
    if (!complete || (e?.message ?? e) !== 'Stream aborted') {
      failure ??= { kind: 'stream', error: networkError(e, 'StreamError'), ms: ms() };
    }
  });
  let writes = [];
  try {
    // Omit startTimeMs so live playback starts at the current edge.
    const { videoStream, audioStream } = stream.start({
      videoFormat: video, audioFormat: audio, isPostLiveDvr: false,
      enabledTrackTypes: EnabledTrackTypes.VIDEO_AND_AUDIO, maxRetries: 0,
    });
    writes = [
      save(videoStream, 'capture.f1.mp4.part', () => complete),
      save(audioStream, 'capture.f2.m4a.part', () => complete),
    ];
    const sizes = await Promise.all(writes);
    if (failure) return failure;
    if (sizes.some(n => !n)) return { kind: 'empty' };
    if (live && overlap < 15000) return { kind: 'short' };
    const result = { kind: 'ok', video: video.itag, audio: audio.itag, overlapMs: overlap };
    if (live) result.audioOffsetMs = audioStartMs - videoStartMs;
    return result;
  } catch {
    await stream.abort().catch(() => {});
    await Promise.allSettled(writes);
    return failure ?? { kind: 'stream', error: 'StreamError', ms: ms() };
  } finally {
    if (stopTask) clearImmediate(stopTask);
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
