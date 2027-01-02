'use strict';

// Stands in for html-minifier-terser, which has no fixed release for
// GHSA-8hjf-fpv2-qp3w and the seven other html-minifier advisories.
// html-minifier 5.8.9 fixes all eight and keeps the minify(html, options) API.
// It renamed a few options, so map the html-minifier-terser names to the new ones.
// html-minifier is ESM only, so load it on first use. minify() is async, as in
// html-minifier-terser 7.

const RENAMED = {
  removeScriptTypeAttributes: 'removeDefaultTypeAttributes',
  removeStyleLinkTypeAttributes: 'removeDefaultTypeAttributes',
  sortClassName: 'sortClassNames',
};

function mapOptions(options) {
  if (options == null) {
    return options;
  }
  const mapped = {};
  for (const [key, value] of Object.entries(options)) {
    const target = RENAMED[key] ?? key;
    // Two old keys share one new key: keep it on if either old key asks for it.
    mapped[target] = target in mapped ? mapped[target] || value : value;
  }
  return mapped;
}

let loaded;

async function minify(html, options) {
  loaded ??= import('html-minifier');
  const {minify: upstream} = await loaded;
  return upstream(html, mapOptions(options));
}

module.exports = {minify, mapOptions};
