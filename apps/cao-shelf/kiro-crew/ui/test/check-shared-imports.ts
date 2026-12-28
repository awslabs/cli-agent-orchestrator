import { readdirSync, readFileSync, statSync } from 'node:fs'
import { dirname, isAbsolute, join, relative, resolve, sep } from 'node:path'
import ts from 'typescript'

export interface Violation {
  file: string
  line: number
  col: number
  specifier: string
}

const SHARED_ROOT = resolve(process.cwd(), '../../shelf-core/ui')

const ALLOWED_EXACT = new Set(['react', 'react/jsx-runtime'])

/** True when `target` is SHARED_ROOT itself or a path below it. */
function insideShared(target: string): boolean {
  const rel = relative(SHARED_ROOT, target)
  return rel === '' || (!isAbsolute(rel) && rel !== '..' && !rel.startsWith('..' + sep))
}

function isAllowed(specifier: string, fileAbsolute: string): boolean {
  if (ALLOWED_EXACT.has(specifier)) return true
  // the build alias maps shelf-core-ui/<path> to SHARED_ROOT/<path>; `..` in <path> must not leave it
  if (specifier.startsWith('shelf-core-ui/')) {
    return insideShared(resolve(SHARED_ROOT, specifier.slice('shelf-core-ui/'.length)))
  }
  if (specifier.startsWith('./') || specifier.startsWith('../')) {
    return insideShared(resolve(dirname(fileAbsolute), specifier))
  }
  return false
}

function extractSpecifier(node: ts.Expression | undefined): string | null {
  if (!node) return null
  if (ts.isStringLiteral(node)) return node.text
  if (ts.isNoSubstitutionTemplateLiteral(node)) return node.text
  return null
}

export function checkSource(source: string, fileName: string, fileAbsolute?: string): Violation[] {
  const absPath = fileAbsolute ?? resolve(SHARED_ROOT, fileName)
  const kind = /\.tsx$/.test(fileName)
    ? ts.ScriptKind.TSX
    : /\.jsx$/.test(fileName)
      ? ts.ScriptKind.JSX
      : /\.[cm]?js$/.test(fileName)
        ? ts.ScriptKind.JS
        : ts.ScriptKind.TS
  const sf = ts.createSourceFile(fileName, source, ts.ScriptTarget.Latest, true, kind)
  const violations: Violation[] = []

  function reportAt(pos: number, specifier: string) {
    const { line, character } = sf.getLineAndCharacterOfPosition(pos)
    violations.push({ file: fileName, line: line + 1, col: character + 1, specifier })
  }
  function report(node: ts.Node, specifier: string) {
    reportAt(node.getStart(sf), specifier)
  }
  /** `import.meta` itself, the receiver of Vite's glob and URL helpers. */
  const isImportMeta = (e: ts.Expression) =>
    ts.isMetaProperty(e) && e.keywordToken === ts.SyntaxKind.ImportKeyword && e.name.text === 'meta'

  function visit(node: ts.Node) {
    if (ts.isImportDeclaration(node) && node.moduleSpecifier) {
      const spec = extractSpecifier(node.moduleSpecifier)
      if (spec === null) {
        report(node, '<non-literal>')
      } else if (!isAllowed(spec, absPath)) {
        report(node, spec)
      }
    } else if (ts.isExportDeclaration(node) && node.moduleSpecifier) {
      const spec = extractSpecifier(node.moduleSpecifier)
      if (spec === null) {
        report(node, '<non-literal>')
      } else if (!isAllowed(spec, absPath)) {
        report(node, spec)
      }
    } else if (ts.isImportEqualsDeclaration(node) && node.moduleReference && ts.isExternalModuleReference(node.moduleReference)) {
      const spec = extractSpecifier(node.moduleReference.expression)
      if (spec === null) {
        report(node, '<non-literal>')
      } else if (!isAllowed(spec, absPath)) {
        report(node, spec)
      }
    } else if (ts.isImportTypeNode(node)) {
      const arg = node.argument
      if (ts.isLiteralTypeNode(arg) && ts.isStringLiteral(arg.literal)) {
        const spec = arg.literal.text
        if (!isAllowed(spec, absPath)) report(node, spec)
      } else {
        report(node, '<non-literal>')
      }
    } else if (ts.isCallExpression(node) && node.expression.kind === ts.SyntaxKind.ImportKeyword) {
      const arg = node.arguments[0]
      const spec = arg ? extractSpecifier(arg) : null
      if (spec === null) {
        report(node, '<non-literal>')
      } else if (!isAllowed(spec, absPath)) {
        report(node, spec)
      }
    } else if (
      ts.isCallExpression(node) &&
      ts.isPropertyAccessExpression(node.expression) &&
      isImportMeta(node.expression.expression)
    ) {
      // Vite's import.meta.glob / globEager expand into imports of every match: never in shared code
      report(node, `import.meta.${node.expression.name.text}()`)
    } else if (
      ts.isNewExpression(node) &&
      ts.isIdentifier(node.expression) &&
      node.expression.text === 'URL' &&
      node.arguments?.length === 2 &&
      ts.isPropertyAccessExpression(node.arguments[1]) &&
      isImportMeta(node.arguments[1].expression)
    ) {
      // new URL('x', import.meta.url) makes Vite bundle the file 'x' as an asset
      const spec = extractSpecifier(node.arguments[0])
      if (spec === null) report(node, '<non-literal>')
      else if (!insideShared(resolve(dirname(absPath), spec))) report(node, spec)
    } else if (
      ts.isCallExpression(node) &&
      ts.isIdentifier(node.expression) &&
      node.expression.text === 'require'
    ) {
      const arg = node.arguments[0]
      const spec = arg ? extractSpecifier(arg) : null
      if (spec === null) {
        report(node, '<non-literal>')
      } else if (!isAllowed(spec, absPath)) {
        report(node, spec)
      }
    }
    ts.forEachChild(node, visit)
  }

  // /// <reference path="..." /> must stay inside the shared folder; /// <reference types="..." /> pulls
  // in a package's types, so it is refused. /// <reference lib="..." /> names a TypeScript lib only.
  for (const ref of sf.referencedFiles) {
    if (!insideShared(resolve(dirname(absPath), ref.fileName))) reportAt(ref.pos, `/// <reference path="${ref.fileName}">`)
  }
  for (const ref of sf.typeReferenceDirectives) reportAt(ref.pos, `/// <reference types="${ref.fileName}">`)

  visit(sf)
  return violations
}

export function checkFile(filePath: string, rootDir: string): Violation[] {
  const source = readFileSync(filePath, 'utf8')
  const rel = relative(rootDir, filePath)
  return checkSource(source, rel, filePath)
}

/** Every file under `dir`, at any depth. */
export function walkAll(dir: string): string[] {
  return readdirSync(dir).flatMap((n) => {
    const p = join(dir, n)
    return statSync(p).isDirectory() ? walkAll(p) : [p]
  })
}

/** The shared folder holds TypeScript sources and their README only. Any other file (.js, .mts, .cts,
 *  .json, .css ...) is refused, so no file type can reach the build without this guard reading it. */
export const ALLOWED_FILE = /(?<!\.d)\.tsx?$|\.md$/

/** The sources the guard parses: every .ts and .tsx file. */
export function walkTs(dir: string): string[] {
  return walkAll(dir).filter((p) => /\.tsx?$/.test(p))
}
