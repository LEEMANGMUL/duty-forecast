// 제설 수방 예측기: 앱 설치용 최소 서비스 워커 (항상 최신 자료를 받도록 캐시하지 않음)
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', () => {});
