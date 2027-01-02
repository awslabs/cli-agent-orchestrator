'use strict';

const assert = require('node:assert/strict');
const {createRequire} = require('node:module');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {SourceMapConsumer} = require('source-map-js');
const selectorParser = require('postcss-selector-parser');
const shellQuote = createRequire(require.resolve('launch-editor'))('shell-quote');
const CachePolicy = createRequire(require.resolve('cacheable-request'))(
  'http-cache-semantics',
);
const cssSelect = require('css-select');
const cssWhat = createRequire(require.resolve('css-select'))('css-what');
const {parseDocument} = require('htmlparser2');

require('../../scripts/test-braces-security.cjs')(
  path.resolve(__dirname, '..'),
);
require('../../scripts/test-picomatch-security.cjs')(path.resolve(__dirname, '..'));

for (const [name, separator] of [
  ['LF', '\n'],
  ['CR', '\r'],
  ['CRLF', '\r\n'],
  ['line separator', '\u2028'],
  ['paragraph separator', '\u2029'],
]) {
  test(`shell quoting rejects ${name} in any argument after a comment`, () => {
    for (const intervening of [[], ['ordinary argument']]) {
      assert.throws(
        () => shellQuote.quote([
          'editor',
          {comment: 'remaining arguments are comments'},
          ...intervening,
          `first${separator}second`,
        ]),
        TypeError,
      );
    }
  });
}

test('shell quoting rejects multiline arguments appended to a parsed comment', () => {
  const tokens = shellQuote.parse('editor report#notes');
  assert.deepEqual(tokens, ['editor', 'report', {comment: 'notes'}]);
  assert.throws(
    () => shellQuote.quote([...tokens, "first 'quoted'\nsecond"]),
    TypeError,
  );
});

test('shell quoting preserves ordinary arguments and line breaks before a comment', () => {
  for (const tokens of [
    ['editor', 'path with spaces', "it's quoted", '$value; still literal', ''],
    ['editor', 'line one\nline two', {comment: 'notes'}],
  ]) {
    assert.deepEqual(shellQuote.parse(shellQuote.quote(tokens)), tokens);
  }
  assert.equal(
    shellQuote.quote(['editor', {comment: 'notes'}, 'ordinary argument']),
    "editor #notes 'ordinary argument'",
  );
});

const request = {
  url: 'https://example.com/resource',
  method: 'GET',
  headers: {},
};

for (const directive of ['private, max-age=60', 'no-store']) {
  test(`a shared cache policy refuses storage of ${directive} responses`, () => {
    const policy = new CachePolicy(
      request,
      {
        status: 200,
        headers: {'cache-control': directive, 'set-cookie': 'session=example'},
      },
      {shared: true},
    );
    assert.equal(policy.storable(), false);
  });
}

test('explicitly public stale responses still obey a permitted max-stale request', () => {
  const policy = new CachePolicy(
    request,
    {
      status: 200,
      headers: {'cache-control': 'public, max-age=1'},
    },
    {shared: true},
  );
  const received = policy.now();
  policy.now = () => received + 2000;
  assert.equal(policy.storable(), true);
  assert.equal(policy.satisfiesWithoutRevalidation(request), false);
  assert.equal(
    policy.satisfiesWithoutRevalidation({
      ...request,
      headers: {'cache-control': 'max-stale=10'},
    }),
    true,
  );
});

test('a wildcard anywhere in Vary prevents reuse', () => {
  const policy = new CachePolicy(request, {
    status: 200,
    headers: {
      'cache-control': 'public, max-age=60',
      vary: 'Accept-Encoding, *',
    },
  });
  assert.equal(policy.satisfiesWithoutRevalidation(request), false);
});

function indexedMap(
  line,
  map = {
    version: 3,
    sources: ['input.js'],
    names: [],
    mappings: 'AAAA',
  },
) {
  return {
    version: 3,
    sections: [{offset: {line, column: 0}, map}],
  };
}

test('indexed source maps preserve ordinary generated positions and sources', () => {
  const consumer = new SourceMapConsumer(indexedMap(5));
  const mappings = [];
  consumer.eachMapping(({generatedLine, originalLine, source}) => {
    mappings.push({generatedLine, originalLine, source});
  });
  assert.deepEqual(mappings, [
    {generatedLine: 6, originalLine: 1, source: 'input.js'},
  ]);
  assert.deepEqual(consumer.sources, ['input.js']);
});

test('indexed source maps bound direct and aggregate nested line offsets', () => {
  assert.doesNotThrow(() => new SourceMapConsumer(indexedMap(10_000_000)));
  for (const map of [
    indexedMap(10_000_001),
    indexedMap(6_000_000, indexedMap(4_000_001)),
  ]) {
    assert.throws(
      () => new SourceMapConsumer(map),
      /Section offset line must not exceed/,
    );
  }
});

test('indexed source maps reject invalid line and column offsets', () => {
  for (const field of ['line', 'column']) {
    for (const value of [-1, 0.5, Infinity]) {
      const map = indexedMap(0);
      map.sections[0].offset[field] = value;
      assert.throws(
        () => new SourceMapConsumer(map),
        /must be non-negative integers/,
      );
    }
  }
});

for (const [selector, classes] of [
  ['.card > .item:hover', ['card', 'item']],
  ['.item\\:active:is([data-label="a,b"], .other)', ['item:active', 'other']],
]) {
  test(`the selector-parser override preserves ${selector}`, () => {
    const ast = selectorParser().astSync(selector);
    const actual = [];
    ast.walkClasses((node) => actual.push(node.value));
    assert.deepEqual(actual, classes);
    assert.equal(ast.toString(), selector);
  });
}

test(
  'Tinypool preserves the Docusaurus worker-thread contract',
  {timeout: 10_000},
  async (t) => {
    const {default: Tinypool} = await import('tinypool');
    const pool = new Tinypool({
      filename: path.join(__dirname, 'fixtures', 'tinypool-worker.cjs'),
      minThreads: 2,
      maxThreads: 2,
      concurrentTasksPerWorker: 1,
      runtime: 'worker_threads',
      isolateWorkers: false,
      workerData: {params: {increment: 3}},
    });
    t.after(() => pool.destroy());
    const results = await Promise.all(
      [2, -4].map((value) => pool.run({value})),
    );
    assert.deepEqual(
      results.map((result) => result.value),
      [5, -1],
    );
    for (const result of results) {
      assert.ok(Number.isInteger(result.workerId) && result.workerId > 0);
    }
  },
);

test('css-what keeps escaped CSS delimiters escaped when it re-emits a selector', () => {
  // CVE-2026-141399/141400/141401: before 8.1.0, `.a\{b` re-emitted as `.a{b`, a raw
  // block delimiter that escapes the selector's scope in whatever consumes the string.
  for (const [selector, emitted] of [
    ['.a\\{b', '.a\\{b'],
    ['.a\\}b', '.a\\}b'],
    ['a;b', 'a\\;b'],
  ]) {
    assert.equal(cssWhat.stringify(cssWhat.parse(selector)), emitted);
  }
  for (const raw of ['div{color:red}', 'p}x{']) {
    assert.throws(() => cssWhat.parse(raw), /Unmatched selector/);
  }
});

test('css-select still matches ordinary selectors through the css-what it loads', () => {
  assert.equal(cssWhat.stringify(cssWhat.parse('div > p, a.b')), 'div > p, a.b');
  const doc = parseDocument('<div class="a"><p id="x">hi</p><span>s</span></div>');
  assert.deepEqual(
    cssSelect.selectAll('div.a > p#x, span:not(.z)', doc).map((node) => node.name),
    ['p', 'span'],
  );
});

test('renderkid\'s css-select 4 still matches selectors through css-what 8', () => {
  // renderkid keeps its own css-select 4.3.0 and htmlparser2 6 (domhandler 4), so the
  // override lifts that copy's css-what two majors too.
  const fromRenderkid = createRequire(require.resolve('renderkid'));
  const legacySelect = fromRenderkid('css-select');
  const legacyDoc = fromRenderkid('htmlparser2').parseDocument(
    '<div class="a"><p id="x">hi</p><span>s</span></div>',
  );
  assert.deepEqual(
    legacySelect.selectAll('div.a > p#x, span:not(.z)', legacyDoc).map((node) => node.name),
    ['p', 'span'],
  );
  const RenderKid = require('renderkid');
  const kid = new RenderKid();
  kid.style({'box > b': {marginLeft: '2'}});
  const plain = (markup) => kid.render(markup).replace(/\u001b\[[0-9;]*m/g, '');
  assert.equal(plain('<box><b>hi</b></box>'), '  hi');
  assert.equal(plain('<box><i>hi</i></box>'), 'hi');
});

test('svgo still inlines selector-scoped styles through css-what 8', () => {
  const {optimize} = require('svgo');
  const {data} = optimize(
    '<svg xmlns="http://www.w3.org/2000/svg"><style>g.a > rect{fill:red}</style>'
      + '<g class="a"><rect width="1" height="1"/></g><rect width="2" height="2"/></svg>',
    {plugins: ['inlineStyles']},
  );
  assert.equal(
    data,
    '<svg xmlns="http://www.w3.org/2000/svg"><g class="a"><rect width="1" height="1" style="fill:red"/></g>'
      + '<rect width="2" height="2"/></svg>',
  );
});

// domutils 4.1.0 fixes CVE-2026-145158 and CVE-2026-145164 to CVE-2026-145168.
// cheerio, cheerio-select and renderkid still ask for domutils 2 or 3, so every
// copy resolves to the private CAO adapter in vendor/ on top of domutils 4.1.2.
const docsRoot = path.resolve(__dirname, '..');
const lockPackages = JSON.parse(
  fs.readFileSync(path.join(docsRoot, 'package-lock.json'), 'utf8'),
).packages;
const adapterKey = 'node_modules/domutils';
const upstreamKey = `${adapterKey}/node_modules/domutils`;

// Find an installed package folder the way Node does, without its "exports" map.
function packageDir(name, fromDir) {
  for (let dir = fromDir; ; dir = path.dirname(dir)) {
    const candidate = path.join(dir, 'node_modules', name);
    if (fs.existsSync(path.join(candidate, 'package.json'))) {
      return fs.realpathSync(candidate);
    }
    if (path.dirname(dir) === dir) {
      throw new Error(`${name} is not installed above ${fromDir}`);
    }
  }
}

function readPackage(dir) {
  return JSON.parse(fs.readFileSync(path.join(dir, 'package.json'), 'utf8'));
}

function lockDomutilsConsumers() {
  return Object.entries(lockPackages)
    .filter(([key, entry]) => key !== adapterKey && key !== '' && entry.dependencies?.domutils)
    .map(([key]) => key);
}

test('every domutils consumer in the lockfile resolves to the CAO adapter', () => {
  const consumers = lockDomutilsConsumers();
  for (const name of ['cheerio', 'css-select', 'htmlparser2']) {
    assert.ok(consumers.includes(`node_modules/${name}`), name);
  }
  assert.ok(consumers.includes('node_modules/renderkid/node_modules/css-select'));
  for (const key of consumers) {
    const adapter = readPackage(packageDir('domutils', path.join(docsRoot, key)));
    assert.equal(adapter.name, 'cao-domutils-compat', key);
    assert.equal(adapter.version, '4.1.2-cao.2', key);
  }
});

test('the lockfile keeps real domutils 4.1.2 under its own name', () => {
  const copies = Object.keys(lockPackages).filter(
    (key) => key === 'domutils' || key.endsWith('/domutils') || lockPackages[key].name === 'domutils',
  );
  assert.deepEqual(copies.sort(), [adapterKey, upstreamKey]);
  assert.match(lockPackages[adapterKey].resolved, /^file:\.\.\/vendor\/cao-domutils-compat-4\.1\.2-cao\.2\.tgz$/);
  const upstream = lockPackages[upstreamKey];
  assert.equal(upstream.version, '4.1.2');
  assert.equal(upstream.name, undefined, 'an npm alias hides the package from scanners');
  assert.equal(upstream.resolved, 'https://registry.npmjs.org/domutils/-/domutils-4.1.2.tgz');
  assert.equal(upstream.license, 'BSD-2-Clause');
  const installed = readPackage(path.join(docsRoot, upstreamKey));
  assert.equal(installed.name, 'domutils');
  assert.equal(installed.version, '4.1.2');
});

test('the domutils adapter keeps the domutils 3 names that css-select 4 and 5 call', () => {
  const domutils = require('domutils');
  for (const name of [
    'hasChildren', 'isCDATA', 'isComment', 'isDocument', 'isTag', 'isText',
    'findOneChild', 'getText', 'textContent', 'findOne', 'findAll',
    'removeSubsets', 'getSiblings', 'prevElementSibling', 'existsOne',
  ]) {
    assert.equal(typeof domutils[name], 'function', name);
  }
  const doc = parseDocument('<p>a</p><!--c--><span>b</span>');
  assert.equal(domutils.isTag(doc.children[0]), true);
  assert.equal(domutils.isComment(doc.children[1]), true);
  assert.equal(domutils.isDocument(doc), true);
  assert.equal(domutils.hasChildren(doc.children[0]), true);
  assert.equal(domutils.isText(doc.children[0].children[0]), true);
  assert.equal(domutils.findOneChild((node) => node.name === 'span', doc.children).name, 'span');
  assert.equal(domutils.findOneChild(() => false, doc.children), undefined);
});

test('domutils walks a deeply nested document without overflowing the stack', () => {
  const domutils = require('domutils');
  const depth = 50000;
  const doc = parseDocument(`${'<b>'.repeat(depth)}x${'</b>'.repeat(depth)}`);
  assert.equal(domutils.textContent(doc), 'x');
  assert.equal(domutils.innerText(doc), 'x');
  assert.equal(domutils.findOne(() => false, doc.children), null);
  assert.equal(domutils.findAll((node) => node.name === 'b', doc.children).length, depth);
});

test('cheerio still loads, selects and reads text through the domutils adapter', () => {
  const cheerio = createRequire(require.resolve('@docusaurus/plugin-content-blog'))('cheerio');
  const $ = cheerio.load('<div class="a"><p id="x">hi <b>there</b></p><p>two</p></div>');
  assert.equal($('div.a > p#x').text(), 'hi there');
  assert.deepEqual($('p').map((_, el) => $(el).text()).get(), ['hi there', 'two']);
  assert.equal($('p:not(#x)').length, 1);
});

// html-minifier-terser has no fixed release for GHSA-8hjf-fpv2-qp3w and seven other
// html-minifier advisories. Every copy resolves to the private html-minifier-compat
// adapter, which runs html-minifier 5.8.9, the first release that fixes all eight.
test('every html-minifier-terser consumer resolves to the CAO adapter', () => {
  const consumers = Object.entries(lockPackages)
    .filter(([key, entry]) => key !== '' && entry.dependencies?.['html-minifier-terser'])
    .map(([key]) => key);
  for (const name of ['@docusaurus/bundler', 'html-webpack-plugin']) {
    assert.ok(consumers.includes(`node_modules/${name}`), name);
  }
  for (const key of consumers) {
    const adapter = readPackage(packageDir('html-minifier-terser', path.join(docsRoot, key)));
    assert.equal(adapter.name, 'cao-html-minifier-compat', key);
  }
  const copies = Object.entries(lockPackages).filter(
    ([key, entry]) => /(^|\/)node_modules\/html-minifier-terser$/.test(key) && !entry.link,
  );
  assert.deepEqual(copies, []);
  assert.equal(lockPackages['node_modules/html-minifier'].version, '5.8.9');
});

test('the html-minifier adapter maps renamed options and minifies', async () => {
  const {minify, mapOptions} = require('html-minifier-terser');
  assert.deepEqual(
    mapOptions({
      removeScriptTypeAttributes: true,
      removeStyleLinkTypeAttributes: false,
      sortClassName: false,
      minifyJS: true,
    }),
    {removeDefaultTypeAttributes: true, sortClassNames: false, minifyJS: true},
  );
  assert.equal(mapOptions(undefined), undefined);
  const html = await minify(
    '<!DOCTYPE html PUBLIC "-//W3C//DTD HTML 4.01//EN"><p  id="a" >hi</p>  ' +
      '<script type="text/javascript">var  a = 1;</script>',
    {
      collapseWhitespace: true,
      removeScriptTypeAttributes: true,
      useShortDoctype: true,
      minifyJS: true,
    },
  );
  assert.equal(html, '<!doctype html><p id="a">hi</p><script>var a=1</script>');
});

test('the docs engines floor meets the html-minifier engines floor', () => {
  const docs = readPackage(docsRoot);
  const minifier = readPackage(packageDir('html-minifier', docsRoot));
  assert.equal(minifier.engines.node, '>=22.13');
  assert.equal(docs.engines.node, '>=22.13.0');
  assert.equal(lockPackages[''].engines.node, docs.engines.node);
});
