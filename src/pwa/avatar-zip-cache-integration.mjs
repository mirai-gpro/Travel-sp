// 起動高速化 A: ビルド時に dist/avatar/*.zip の sha256・サイズを求め、
// Service Worker 用スクリプト dist/avatar-zip-cache-sw.js を出力する（Workbox の sw.js が importScripts で読む）。
// ZIP 自体は precache しない（実際に使われたアバターだけを実行時にキャッシュする）。
import { createHash } from 'node:crypto';
import { readFileSync, readdirSync, writeFileSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { join } from 'node:path';

export const AVATAR_ZIP_CACHE_SW = 'avatar-zip-cache-sw.js';

export default function avatarZipCache() {
  return {
    name: 'avatar-zip-cache',
    hooks: {
      'astro:build:done': async ({ dir, logger }) => {
        const distDir = fileURLToPath(dir);
        const avatarDir = join(distDir, 'avatar');
        const manifest = {};
        if (existsSync(avatarDir)) {
          for (const name of readdirSync(avatarDir).sort()) {
            if (!name.endsWith('.zip')) continue;
            const buf = readFileSync(join(avatarDir, name));
            manifest[`/avatar/${name}`] = {
              sha256: createHash('sha256').update(buf).digest('hex'),
              size: buf.length,
            };
          }
        }
        const template = readFileSync(new URL('./avatar-zip-cache-sw.template.js', import.meta.url), 'utf8');
        if (template.split('__AVATAR_ZIP_MANIFEST__').length !== 2) {
          throw new Error('avatar-zip-cache: template must contain the placeholder exactly once');
        }
        writeFileSync(join(distDir, AVATAR_ZIP_CACHE_SW),
          template.replace('__AVATAR_ZIP_MANIFEST__', JSON.stringify(manifest)));
        logger.info(`${AVATAR_ZIP_CACHE_SW}: ${Object.keys(manifest).length} zip(s) in manifest`);
      },
    },
  };
}
