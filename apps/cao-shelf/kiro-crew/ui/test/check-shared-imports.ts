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

  function report(node: ts.Node, specifier: string) {
    const { line, character } = sf.getLineAndCharacterOfPosition(node.getStart(sf))
    violations.push({ file: fileName, line: line + 1, col: character + 1, specifier })
  }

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

  visit(sf)
  return violations
}

export function checkFile(filePath: string, rootDir: string): Violation[] {
  const source = readFileSync(filePath, 'utf8')
  const rel = relative(rootDir, filePath)
  return checkSource(source, rel, filePath)
}

/** Every file the build or the type checker can read: .ts, .tsx (declaration files too), .js, .jsx, .mjs, .cjs. */
export function walkTs(dir: string): string[] {
  return readdirSync(dir).flatMap((n) => {
    const p = join(dir, n)
    if (statSync(p).isDirectory()) return walkTs(p)
    return /\.(ts|tsx|js|jsx|mjs|cjs)$/.test(n) ? [p] : []
  })
}
