/** 页面只用组件库拼，规则见 README.md。放进 eslint.config.js 的列表里。 */
export default {
  files: ['src/**/*.tsx'],
  ignores: ['src/components/ui/**'],
  rules: {
    'no-restricted-syntax': ['error',
      { selector: 'JSXOpeningElement[name.name=/^(button|input|select|textarea|table)$/]', message: '用 components/ui 里的组件，不直接写原生元素' },
      { selector: 'Literal[value=/text-\\[\\d+px\\]/], TemplateElement[value.raw=/text-\\[\\d+px\\]/]', message: '字号只用 xs / sm / base / lg / xl' },
    ],
  },
}
