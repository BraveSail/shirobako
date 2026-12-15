// Intercept media only. The real SABR worker still speaks to Python on both pipes.
import { StreamProtectionStatus, UMPPartId, VideoPlaybackAbrRequest } from 'googlevideo/protos';

const statuses = [2, 2, 1, 3];
const tokens = ['initial-fixture', 'replacement-one', 'replacement-two', 'replacement-two'];
let index = 0;
globalThis.fetch = async (url, { body }) => {
  const { streamerContext } = VideoPlaybackAbrRequest.decode(body);
  if (url.hostname !== 'fixture.googlevideo.com' || index >= statuses.length ||
      Buffer.from(streamerContext.poToken).toString() !== tokens[index]) {
    throw new Error('Unexpected request');
  }
  const payload = StreamProtectionStatus.encode({ status: statuses[index++] }).finish();
  return new Response(Uint8Array.of(UMPPartId.STREAM_PROTECTION_STATUS, payload.length, ...payload), {
    headers: { 'content-type': 'application/vnd.yt-ump' },
  });
};
