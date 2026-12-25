import js from '@eslint/js'
import eslintReact from '@eslint-react/eslint-plugin'
import tsParser from '@typescript-eslint/parser'
import tsPlugin from '@typescript-eslint/eslint-plugin'

const DOM = 'JSXOpeningElement[name.type="JSXIdentifier"][name.name=/^[a-z]/]'

const SRC = 'hermes/ui/src/**/*.{ts,tsx}'
const SHARED = 'shelf-core/ui/**/*.{ts,tsx}'

export default [
  js.configs.recommended,
  ...tsPlugin.configs['flat/recommended'],
  { files: [SRC, SHARED], ...eslintReact.configs['recommended-typescript'] },
  {
    files: ['shelf-core/ui/types.ts'],
    linterOptions: { reportUnusedDisableDirectives: 'off' },
  },
  {
    files: [SRC, SHARED],
    languageOptions: {
      parser: tsParser,
      ecmaVersion: 2022,
      sourceType: 'module',
      parserOptions: { ecmaFeatures: { jsx: true } },
    },
    rules: {
      '@eslint-react/dom-no-dangerously-set-innerhtml': 'error',
      '@eslint-react/dom-no-dangerously-set-innerhtml-with-children': 'error',
      '@eslint-react/no-missing-key': 'error',
      '@eslint-react/naming-convention-ref-name': 'off',
      'no-restricted-syntax': [
        'error',
        {
          selector: 'JSXAttribute[name.name="dangerouslySetInnerHTML"]',
          message: 'CAO strings are untrusted: never inject markup.',
        },
        {
          selector: `${DOM} > JSXAttribute[name.name="style"]`,
          message: 'Use a class from the stylesheet, not an inline style.',
        },
        {
          selector: `${DOM} > JSXAttribute[name.name="target"]`,
          message: 'The page does not open links in new windows.',
        },
      ],
    },
  },
]
