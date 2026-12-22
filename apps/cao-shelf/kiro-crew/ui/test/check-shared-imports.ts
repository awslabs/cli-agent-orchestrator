import { readdirSync, readFileSync, statSync } from 'node:fs'
import { dirname, join, relative, resolve } from 'node:path'
import ts from 'typescript'

export interface Violation {
  file: string
  line: number
  col: number
  specifier: string
}

const SHARED_ROOT = resolve(process.cwd(), '../../shelf-core/ui')

const ALLOWED_EXACT = new Set(['react', 'react/jsx-runtime'])

function isAllowed(specifier: string, fileAbsolute: string): boolean {
  if (ALLOWED_EXACT.has(specifier)) return true
  if (specifier.startsWith('shelf-core-ui/')) return true
  if (specifier.startsWith('./') || specifier.startsWith('../')) {
    const resolved = resolve(dirname(fileAbsolute), specifier)
    const rel = relative(SHARED_ROOT, resolved)
    return !rel.startsWith('..')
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
  const kind = fileName.endsWith('.tsx') ? ts.ScriptKind.TSX : ts.ScriptKind.TS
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

export function walkTs(dir: string): string[] {
  return readdirSync(dir).flatMap((n) => {
    const p = join(dir, n)
    if (statSync(p).isDirectory()) return walkTs(p)
    return /\.(ts|tsx)$/.test(n) && !n.endsWith('.d.ts') ? [p] : []
  })
}
