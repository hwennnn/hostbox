import { notices } from '../../lib/notices.mjs';

export const dynamic = 'force-static';

export function GET() {
  return new Response(new Uint8Array(notices()), { headers: { 'content-type': 'text/plain; charset=utf-8' } });
}
