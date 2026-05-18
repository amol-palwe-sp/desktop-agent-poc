import { Jimp } from 'jimp';

/**
 * Resize a screenshot to a max width before sending to Bedrock.
 * Saves on tokens and latency. Aspect ratio is preserved.
 *
 * @param pngBuffer - raw PNG bytes from the operator
 * @param maxWidth - target max width in pixels; if image is smaller, returned as-is
 * @returns JPEG-encoded buffer (smaller than PNG for screenshots) and base64 string
 */
export async function resizeForVision(
  pngBuffer: Buffer,
  maxWidth: number,
): Promise<{ jpegBuffer: Buffer; base64: string; width: number; height: number }> {
  const image = await Jimp.read(pngBuffer);
  const origW = image.bitmap.width;
  const origH = image.bitmap.height;

  if (origW > maxWidth) {
    const ratio = maxWidth / origW;
    image.resize({ w: maxWidth, h: Math.round(origH * ratio) });
  }

  const jpegBuffer = await image.getBuffer('image/jpeg', { quality: 80 });
  const buffer = Buffer.isBuffer(jpegBuffer) ? jpegBuffer : Buffer.from(jpegBuffer);

  return {
    jpegBuffer: buffer,
    base64: buffer.toString('base64'),
    width: image.bitmap.width,
    height: image.bitmap.height,
  };
}

/**
 * Detect the media type of an image buffer by inspecting magic bytes.
 * Mirrors detectMediaType() from BedrockAnthropicClient.java.
 */
export function detectMediaType(bytes: Buffer): 'image/jpeg' | 'image/png' {
  if (bytes.length < 3) return 'image/png';
  if (bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff) {
    return 'image/jpeg';
  }
  return 'image/png';
}
