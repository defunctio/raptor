const fs = require('node:fs');
const url = 'http://127.0.0.1:6798/';

// Serve exactly the standalone file from memory. A dependency on any
// second resource is a failure, even when CI has internet access.
module.exports = async (page, errors) => {
  const body = fs.readFileSync('index.html');
  await page.context().setOffline(true);
  await page.route('**/*', async route => {
    if (route.request().url() === url && route.request().isNavigationRequest()) {
      return route.fulfill({contentType: 'text/html; charset=utf-8', body});
    }
    errors.push('unexpected resource request');
    return route.abort();
  });
  await page.goto(url);
};
