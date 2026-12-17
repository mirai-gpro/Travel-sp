/*
 * アバター ZIP の永続キャッシュ（起動高速化 A）。Service Worker 内で動く。
 * ビルド時に src/pwa/avatar-zip-cache-integration.mjs が下の MANIFEST の値を
 * 実ファイルの sha256・サイズで置き換えて dist/avatar-zip-cache-sw.js を出力し、
 * Workbox の sw.js が importScripts で読み込む。
 *
 * - renderer へ渡す URL（/avatar/xxx.zip）は変えない。同じ URL のリクエストに、検証済みの
 *   キャッシュを返す（Blob URL は renderer の .zip パス判定に通らないため使わない）。
 * - キャッシュは「実際に要求された ZIP」だけ。内容のハッシュで版を区別する（ZIP 更新時は別キー）。
 * - キャッシュ命中時はネットワークに問い合わせない。返す前に sha256 とサイズを検証し、
 *   一致しなければ削除してネットワークから取り直す（壊れたキャッシュを成功扱いにしない）。
 * - 結果（cache / network、時間、バイト数、保存の成否）は要求元ページへ postMessage で報告する。
 */
/* eslint-disable no-restricted-globals */
(function () {
  'use strict';

  var MANIFEST = __AVATAR_ZIP_MANIFEST__;       // { "/avatar/meruru.zip": { sha256, size }, ... }
  var CACHE_NAME = 'travel-avatar-zip-v1';
  var MAX_ENTRIES = 3;                           // 使ったアバターだけを最大3件（古いものから削除）
  var STORED_AT = 'x-avatar-stored-at';
  var inflight = new Map();                      // 同じ ZIP の同時取得・二重保存を防ぐ

  function now() { return (self.performance && performance.now) ? performance.now() : Date.now(); }

  function hex(buf) {
    var b = new Uint8Array(buf), s = '';
    for (var i = 0; i < b.length; i++) s += (b[i] < 16 ? '0' : '') + b[i].toString(16);
    return s;
  }

  function verify(buf, entry) {
    if (buf.byteLength !== entry.size) return Promise.resolve(false);
    return crypto.subtle.digest('SHA-256', buf).then(function (d) { return hex(d) === entry.sha256; });
  }

  function report(clientId, data) {
    data.type = 'AVATAR_ZIP_CACHE';
    if (!clientId) return Promise.resolve();
    return self.clients.get(clientId).then(function (c) { if (c) c.postMessage(data); })
      .catch(function () {});
  }

  function zipResponse(buf) {
    return new Response(buf, {
      status: 200,
      headers: { 'Content-Type': 'application/zip', 'Content-Length': String(buf.byteLength) },
    });
  }

  function cacheKey(path, entry) { return path + '?sha256=' + entry.sha256; }

  // 同じパスの古い版を消し、件数の上限を超えた分を古い順に消す
  function prune(cache, keepKey) {
    return cache.keys().then(function (reqs) {
      var keepPath = new URL(keepKey, self.location.origin).pathname;
      var others = [];
      var jobs = reqs.map(function (r) {
        var u = new URL(r.url);
        if (u.pathname + u.search === keepKey) return null;
        if (u.pathname === keepPath) return cache.delete(r);
        return cache.match(r).then(function (res) {
          others.push({ req: r, at: Number((res && res.headers.get(STORED_AT)) || 0) });
        });
      });
      return Promise.all(jobs).then(function () {
        others.sort(function (a, b) { return a.at - b.at; });
        var excess = others.length + 1 - MAX_ENTRIES;
        return Promise.all(others.slice(0, Math.max(0, excess)).map(function (o) { return cache.delete(o.req); }));
      });
    });
  }

  // ネットワークから取得し、検証できたものだけを保存する
  function fetchAndStore(request, path, entry, key) {
    var t0 = now();
    return fetch(request).then(function (res) {
      if (!res.ok) {
        // 失敗応答はそのまま返す（保存しない）。同時に待っている要求にも渡せるよう本文を読んでおく
        return res.arrayBuffer().then(function (body) {
          return { failed: { body: body, status: res.status, statusText: res.statusText, headers: res.headers },
                   info: { source: 'network', status: res.status, stored: 'not_ok' } };
        });
      }
      return res.arrayBuffer().then(function (buf) {
        var tFetch = now() - t0;
        return verify(buf, entry).then(function (ok) {
          var info = { source: 'network', status: res.status, bytes: buf.byteLength,
                       network_ms: Math.round(tFetch) };
          if (!ok) {
            // デプロイ途中などで manifest と実ファイルが一致しない → 保存しない（ネットワークの応答はそのまま返す）
            info.stored = 'hash_mismatch';
            return { buf: buf, info: info };
          }
          var stored = caches.open(CACHE_NAME).then(function (cache) {
            var headers = { 'Content-Type': 'application/zip', 'Content-Length': String(buf.byteLength) };
            headers[STORED_AT] = String(Date.now());
            var toStore = new Response(buf, { status: 200, headers: headers });
            return cache.put(key, toStore).then(function () { return prune(cache, key); });
          }).then(function () { return 'ok'; }, function (e) {
            return 'failed:' + ((e && e.name) || 'Error');   // 容量超過など。保存できなかったことを報告する
          });
          return stored.then(function (s) { info.stored = s; return { buf: buf, info: info }; });
        });
      });
    });
  }

  function serve(event, path, entry) {
    var t0 = now();
    var key = cacheKey(path, entry);
    var clientId = event.resultingClientId || event.clientId;
    return caches.open(CACHE_NAME).then(function (cache) {
      return cache.match(key).then(function (hit) {
        if (!hit) return null;
        var tRead0 = now();
        return hit.arrayBuffer().then(function (buf) {
          var readMs = now() - tRead0;
          var tV0 = now();
          return verify(buf, entry).then(function (ok) {
            if (ok) {
              report(clientId, { path: path, source: 'cache', bytes: buf.byteLength,
                                 cache_read_ms: Math.round(readMs), verify_ms: Math.round(now() - tV0),
                                 total_ms: Math.round(now() - t0) });
              return zipResponse(buf);
            }
            // 壊れている → 削除してネットワークから取り直す（成功扱いにしない）
            report(clientId, { path: path, source: 'cache_corrupt', bytes: buf.byteLength });
            return cache.delete(key).then(function () { return null; });
          });
        });
      });
    }).catch(function (e) {
      report(clientId, { path: path, source: 'cache_error', error: (e && e.name) || 'Error' });
      return null;
    }).then(function (cached) {
      if (cached) return cached;
      var p = inflight.get(key);
      var shared = !!p;
      if (!p) {
        p = fetchAndStore(event.request, path, entry, key);
        inflight.set(key, p);
        p.then(function () { inflight.delete(key); }, function () { inflight.delete(key); });
      }
      return p.then(function (r) {
        var info = Object.assign({ path: path, shared: shared, total_ms: Math.round(now() - t0) }, r.info);
        report(clientId, info);
        if (r.buf) return zipResponse(r.buf);
        return new Response(r.failed.body, { status: r.failed.status, statusText: r.failed.statusText,
                                             headers: r.failed.headers });
      });
    });
  }

  self.addEventListener('fetch', function (event) {
    var req = event.request;
    if (req.method !== 'GET' || req.headers.has('range')) return;
    var url = new URL(req.url);
    if (url.origin !== self.location.origin || url.search) return;
    var entry = MANIFEST[url.pathname];
    if (!entry) return;
    event.respondWith(serve(event, url.pathname, entry));
  });
})();
