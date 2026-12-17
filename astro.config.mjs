// astro.config.mjs
import { defineConfig } from 'astro/config';
import AstroPWA from '@vite-pwa/astro';
import avatarZipCache, { AVATAR_ZIP_CACHE_SW } from './src/pwa/avatar-zip-cache-integration.mjs';

export default defineConfig({
  output: 'static',
  build: {
    assets: 'assets'
  },
  server: {
    port: 4321,
    host: true
  },
  vite: {
    envPrefix: 'PUBLIC_',
    build: {
      charset: 'utf8'
    }
  },
  integrations: [
    // 起動高速化 A: アバター ZIP の永続キャッシュ（SW 用スクリプトを生成。AstroPWA より先に実行する）
    avatarZipCache(),
    AstroPWA({
      registerType: 'autoUpdate',
      // ▼▼▼ 重要: 生成されるファイル名をHTMLと一致させる ▼▼▼
      manifestFilename: 'manifest.webmanifest',
      // ▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲▲

      includeAssets: ['favicon.svg', 'apple-touch-icon.png'],
      manifest: {
        name: 'Travel AI',
        short_name: 'Travel AI',
        description: '旅行をサポートするAIアプリ',
        theme_color: '#ffffff',
        background_color: '#ffffff',
        display: 'standalone',
        scope: '/',
        start_url: '/',
        icons: [
          {
            src: 'pwa-192x192.png', // publicフォルダにこの画像があること！
            sizes: '192x192',
            type: 'image/png'
          },
          {
            src: 'pwa-512x512.png', // publicフォルダにこの画像があること！
            sizes: '512x512',
            type: 'image/png'
          }
        ]
      },
      workbox: {
        // ★★★ 修正箇所: '/404' から '/index.html' に変更 ★★★
        // これでファイル未検出エラーがなくなり、SWが正常起動します
        navigateFallback: '/index.html',
        globPatterns: ['**/*.{css,js,html,svg,png,ico,txt}'],
        // 起動高速化 A: 使ったアバターの ZIP だけを Cache Storage に保存して返す（ZIP は precache しない）
        importScripts: [AVATAR_ZIP_CACHE_SW]
      }
    })
  ]
});
