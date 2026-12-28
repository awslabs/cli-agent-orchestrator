// domutils 4 fixes CVE-2026-145158 and CVE-2026-145164..145168.
// domutils 4 no longer re-exports the domhandler node guards or findOneChild.
// css-select 4 and 5 (used by cheerio-select and renderkid) still call them.
// This shim gives those callers the domutils 3 API on top of domutils 4.
// The package name is not domutils, so this import finds the nested real domutils.
export * from 'domutils';
export {
  hasChildren,
  isCDATA,
  isComment,
  isDocument,
  isTag,
  isText,
} from 'domhandler';

export function findOneChild(test, nodes) {
  return nodes.find(test);
}
