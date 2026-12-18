// Module resolution for loading desktop/plugin.js unchanged: the Hermes SDK resolves to the stub,
// and React resolves from this folder's node_modules (plugin.js lives outside it), so the page
// and the tests share one React.
const HERE = new URL('./page.test.mjs', import.meta.url).href

export async function resolve(specifier, context, nextResolve) {
  if (specifier === '@hermes/plugin-sdk') {
    return { url: new URL('./sdk-stub.mjs', import.meta.url).href, shortCircuit: true }
  }
  if (specifier === 'react' || specifier.startsWith('react/') || specifier.startsWith('react-dom')) {
    return nextResolve(specifier, { ...context, parentURL: HERE })
  }
  return nextResolve(specifier, context)
}
