// egress-stealth.js — init-script для agent-browser: убирает признаки автоматизации,
// чтобы сеанс выглядел обычным десктоп-Chrome и не ловил антибот. Ставится setup-egress.sh.
// Выполняется в каждом документе ДО скриптов страницы.
(() => {
  const def = (obj, prop, get) => {
    try { Object.defineProperty(obj, prop, { get, configurable: true }); } catch (e) { /* noop */ }
  };

  // navigator.webdriver = undefined (главный маркер headless/automation)
  def(Object.getPrototypeOf(navigator), 'webdriver', () => undefined);

  // Язык и платформа как у десктоп-Windows
  def(navigator, 'languages', () => ['ru-RU', 'ru', 'en-US', 'en']);
  def(navigator, 'platform', () => 'Win32');
  def(navigator, 'hardwareConcurrency', () => 8);
  def(navigator, 'deviceMemory', () => 8);

  // userAgentData как у Windows-Chrome
  try {
    const brands = [
      { brand: 'Chromium', version: '158' },
      { brand: 'Not(A:Brand', version: '24' },
      { brand: 'Google Chrome', version: '158' },
    ];
    def(navigator, 'userAgentData', () => ({
      brands,
      mobile: false,
      platform: 'Windows',
      getHighEntropyValues: () => Promise.resolve({
        platform: 'Windows', platformVersion: '10.0.0', architecture: 'x86', bitness: '64',
        model: '', uaFullVersion: '158.0.0.0', fullVersionList: brands,
      }),
      toJSON: () => ({ brands, mobile: false, platform: 'Windows' }),
    }));
  } catch (e) { /* noop */ }

  // chrome.runtime присутствует (как в обычном Chrome)
  try {
    window.chrome = window.chrome || {};
    window.chrome.runtime = window.chrome.runtime || {};
  } catch (e) { /* noop */ }

  // permissions.query не выдаёт headless-поведение для notifications
  try {
    const orig = navigator.permissions && navigator.permissions.query;
    if (orig) {
      navigator.permissions.query = (p) =>
        p && p.name === 'notifications'
          ? Promise.resolve({ state: Notification.permission })
          : orig(p);
    }
  } catch (e) { /* noop */ }
})();
