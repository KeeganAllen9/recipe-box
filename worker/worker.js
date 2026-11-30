// Recipe Box upload relay. Takes files from the site's Add page (no login) and commits
// them to the repo's "inbox" branch, where tools/ingest.py picks them up.
const MAX_FILES = 8;
const MAX_BYTES = 10 * 1024 * 1024;
const TYPES = /^(image\/[\w.+-]+|application\/pdf|text\/plain|text\/markdown)$/;
const EXTS = /\.(jpe?g|png|webp|heic|heif|gif|bmp|tiff?|pdf|txt|md)$/i;

export default {
  async fetch(req, env) {
    const allowed = env.ALLOWED_ORIGIN || 'https://keeganallen9.github.io';
    const cors = {
      'Access-Control-Allow-Origin': allowed,
      'Access-Control-Allow-Methods': 'POST, OPTIONS',
      'Access-Control-Allow-Headers': 'Content-Type',
    };
    const json = (o, status = 200) => new Response(JSON.stringify(o), { status, headers: { ...cors, 'Content-Type': 'application/json' } });
    if (req.method === 'OPTIONS') return new Response(null, { headers: cors });
    if (req.method !== 'POST') return new Response('Recipe Box upload relay', { headers: cors });

    const origin = req.headers.get('Origin');
    if (origin && origin !== allowed) return json({ error: 'Not allowed from here' }, 403);
    if (Number(req.headers.get('Content-Length') || 0) > MAX_FILES * MAX_BYTES + 100000) return json({ error: 'Upload too big' }, 413);

    let form;
    try { form = await req.formData(); } catch { return json({ error: 'Bad upload' }, 400); }
    if (form.get('website')) return json({ ok: true }); // honeypot, bots fill it in
    if (env.UPLOAD_CODE && form.get('code') !== env.UPLOAD_CODE) return json({ error: 'Wrong upload code' }, 403);

    const isFile = f => f && typeof f === 'object' && f.size > 0;
    const files = form.getAll('files').filter(isFile);
    const dish = form.getAll('dish').filter(isFile).slice(0, 1);
    const link = clip(form.get('link'), 2000);
    if (link && !/^https?:\/\/[^\s]+$/i.test(link)) return json({ error: 'That link doesn\'t look right' }, 400);
    if (!files.length && !link) return json({ error: 'Send a file or a link' }, 400);
    if (files.length + dish.length > MAX_FILES) return json({ error: `Up to ${MAX_FILES} files at a time` }, 400);
    for (const f of [...files, ...dish]) {
      if (f.size > MAX_BYTES) return json({ error: `${f.name} is over 10 MB` }, 400);
      if (!TYPES.test(f.type || '') && !EXTS.test(f.name || '')) return json({ error: `${f.name} isn't a photo, PDF or text file` }, 400);
    }

    const id = new Date().toISOString().replace(/[:.]/g, '-').replace('Z', '') + '-' + crypto.randomUUID().slice(0, 6);
    const meta = {
      uploaded_by: clip(form.get('name'), 60),
      note: clip(form.get('note'), 500),
      link: link || undefined,
      received: new Date().toISOString(),
      files: [],
    };
    try {
      for (const [i, f] of files.entries()) {
        const name = `${String(i + 1).padStart(2, '0')}-${safeName(f.name)}`;
        await put(env, `inbox/${id}/${name}`, await f.arrayBuffer(), `Upload ${id}`);
        meta.files.push(name);
      }
      for (const f of dish) {
        // "dish-" tells the ingest script this is a photo of the finished food, not a recipe page
        const name = `dish-${safeName(f.name)}`;
        await put(env, `inbox/${id}/${name}`, await f.arrayBuffer(), `Upload ${id}`);
        meta.files.push(name);
      }
      // meta.json goes last, so the ingest script knows the upload is complete
      await put(env, `inbox/${id}/meta.json`, new TextEncoder().encode(JSON.stringify(meta, null, 2)), `Upload ${id}`);
    } catch (e) {
      console.log(e.message);
      return json({ error: 'Couldn\'t save the upload, try again in a bit' }, 502);
    }
    return json({ ok: true, id });
  },
};

const clip = (v, n) => String(v || '').replace(/[\u0000-\u001f]/g, ' ').trim().slice(0, n);

function safeName(name) {
  const m = String(name || 'file').toLowerCase().match(/^(.*?)(\.[a-z0-9]{1,5})?$/);
  const stem = (m[1] || 'file').replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 40) || 'file';
  return stem + (m[2] || '');
}

async function put(env, path, buf, message) {
  const res = await fetch(`https://api.github.com/repos/${env.REPO}/contents/${path}`, {
    method: 'PUT',
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: 'application/vnd.github+json',
      'User-Agent': 'recipe-box-relay',
    },
    body: JSON.stringify({ message, content: b64(buf), branch: env.BRANCH || 'inbox' }),
  });
  if (!res.ok) throw new Error(`GitHub ${res.status}: ${await res.text()}`);
}

function b64(buf) {
  const bytes = new Uint8Array(buf);
  let s = '';
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return btoa(s);
}