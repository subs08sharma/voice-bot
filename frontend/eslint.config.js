import js from '@eslint/js'
import tseslint from 'typescript-eslint'
import hooks from 'eslint-plugin-react-hooks'

export default [
  { ignores: ['dist', 'node_modules'] },
  { files: ['**/*.{ts,tsx}'], ...js.configs.recommended },
  ...tseslint.configs.recommended,
  { files: ['**/*.{ts,tsx}'], plugins: { 'react-hooks': hooks },
    rules: { 'no-undef': 'off', 'react-hooks/rules-of-hooks': 'error',
      'react-hooks/exhaustive-deps': 'error' } },
]
