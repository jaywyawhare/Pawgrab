import { oneDark } from 'react-syntax-highlighter/dist/esm/styles/prism'

const transparent = (selector) => ({ ...oneDark[selector], background: 'transparent' })

export const codeTheme = {
  ...oneDark,
  'pre[class*="language-"]': transparent('pre[class*="language-"]'),
  'code[class*="language-"]': transparent('code[class*="language-"]'),
}
