/** 组件库的颜色、字号、圆角和字体。用它的项目在 tailwind.config.js 里写 presets: [preset]。
 * @type {import('tailwindcss').Config} */
export default {
  theme: {
    // 全站只有这五级字号，写不出别的
    fontSize: {
      xs: ['12px', '18px'],
      sm: ['14px', '22px'],
      base: ['16px', '24px'],
      lg: ['20px', '28px'],
      xl: ['26px', '36px'],
    },
    // 控件 6，容器 10，圆点 full
    borderRadius: { none: '0', sm: '3px', DEFAULT: '6px', md: '6px', lg: '10px', full: '9999px' },
    extend: {
      colors: {
        // 取自标志：绿 #55A763、墨蓝 #34536C
        primary: {
          50: 'rgb(var(--nf-accent-soft) / <alpha-value>)',
          100: '#D6EBDC',
          200: '#B0D8BB',
          300: '#82C894',
          400: '#55A763',
          500: '#3B8F4D',
          600: '#1F7A3D',
          700: 'rgb(var(--nf-accent-text) / <alpha-value>)',
          800: '#144E29',
        },
        /** 只给标志用。 */
        brand: 'rgb(var(--nf-brand) / <alpha-value>)',
        success: { 500: '#1F7A3D', 600: 'rgb(var(--nf-accent-text) / <alpha-value>)' },
        warning: { 500: '#C27400', 600: 'rgb(var(--nf-warning-text) / <alpha-value>)' },
        error: { 500: '#C8372D', 600: 'rgb(var(--nf-error-text) / <alpha-value>)' },
        evidence: {
          DEFAULT: 'rgb(var(--nf-evidence) / <alpha-value>)',
          strong: 'rgb(var(--nf-evidence-strong) / <alpha-value>)',
        },
        bg: {
          primary: 'rgb(var(--nf-bg-primary) / <alpha-value>)',
          secondary: 'rgb(var(--nf-bg-secondary) / <alpha-value>)',
          tertiary: 'rgb(var(--nf-bg-tertiary) / <alpha-value>)',
          card: 'rgb(var(--nf-bg-card) / <alpha-value>)',
          hover: 'rgb(var(--nf-bg-hover) / <alpha-value>)',
        },
        text: {
          primary: 'rgb(var(--nf-text-primary) / <alpha-value>)',
          secondary: 'rgb(var(--nf-text-secondary) / <alpha-value>)',
          muted: 'rgb(var(--nf-text-muted) / <alpha-value>)',
        },
        border: {
          default: 'rgb(var(--nf-border-default) / <alpha-value>)',
          strong: 'rgb(var(--nf-border-strong) / <alpha-value>)',
        },
      },
      // 只用系统字体：内网也一致，不等外部下载。先拉丁后中文，数字和字母不会落到中文字体上
      fontFamily: {
        sans: ['-apple-system', 'BlinkMacSystemFont', '"Segoe UI"', '"PingFang SC"', '"Microsoft YaHei UI"', '"Microsoft YaHei"', '"Noto Sans CJK SC"', 'sans-serif'],
        mono: ['ui-monospace', 'SFMono-Regular', 'Menlo', 'Consolas', 'monospace'],
      },
    },
  },
}
