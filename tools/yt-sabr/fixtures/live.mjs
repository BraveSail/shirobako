// Offline transport for the Python integration test. Feed self-initializing
// fMP4 fragments through the real SabrStream and the production file writers.
import { FormatInitializationMetadata, MediaHeader, UMPPartId } from 'googlevideo/protos';
import { CompositeBuffer, UmpWriter } from 'googlevideo/ump';
import { createInterface } from 'node:readline';
import { readFileSync } from 'node:fs';
import { download } from '../sabr.mjs';

const reader = createInterface({ input: process.stdin });
const input = JSON.parse((await reader[Symbol.asyncIterator]().next()).value);
reader.close();
const buffer = new CompositeBuffer();
const writer = new UmpWriter(buffer);
for (const { itag, mimeType, startMs } of input.formats) {
  const file = readFileSync(`${itag}.mp4`);
  const offsets = [];
  for (let pos = 0; pos < file.length;) {
    const size = file.readUInt32BE(pos);
    if (size < 8) throw new Error('Invalid fMP4 box size');
    if (file.toString('ascii', pos + 4, pos + 8) === 'moof') offsets.push(pos);
    pos += size;
  }
  if (offsets.length !== 3) throw new Error('Expected three fMP4 fragments');
  const init = file.subarray(0, offsets[0]);
  const videoId = input.id;
  writer.write(UMPPartId.FORMAT_INITIALIZATION_METADATA, FormatInitializationMetadata.encode({
    videoId, formatId: { itag }, mimeType,
  }).finish());
  offsets.forEach((pos, i) => {
    const bytes = file.subarray(pos, offsets[i + 1]);
    const headerId = i + 1;
    writer.write(UMPPartId.MEDIA_HEADER, MediaHeader.encode({
      videoId, itag, headerId, segmentNum: i + 1, startMs: String(startMs + i * 5760),
      durationMs: '5760', segmentLengthBytes: String(init.length + bytes.length),
    }).finish());
    writer.write(UMPPartId.MEDIA, Buffer.concat([Buffer.of(headerId), init, bytes]));
    writer.write(UMPPartId.MEDIA_END, Uint8Array.of(headerId));
  });
}

const result = await download(input, async (_, options) => {
  if (options.method !== 'POST' || options.proxy !== input.proxy) throw new Error('Unexpected route');
  // Keep the broadcast open until the helper observes 16s of shared media.
  const body = new ReadableStream({
    start(controller) {
      controller.enqueue(Buffer.concat(buffer.chunks));
      const timer = setTimeout(() => controller.error(new Error('Live stop timed out')), 5000);
      options.signal.addEventListener('abort', () => {
        clearTimeout(timer);
        controller.close();
      }, { once: true });
    },
  });
  return new Response(body, { headers: { 'content-type': 'application/vnd.yt-ump' } });
});
console.log(JSON.stringify(result));
