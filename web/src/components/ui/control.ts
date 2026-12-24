/** 输入框、下拉框、文本域共用的外观，三者放在一排时高度和边框一致。 */
export const CONTROL = [
  'w-full rounded border border-border-strong bg-bg-card text-sm text-text-primary transition-colors placeholder:text-text-muted',
  'hover:border-text-muted focus:border-primary-600 focus:outline-none focus:ring-2 focus:ring-primary-600/20',
  'disabled:cursor-not-allowed disabled:border-border-default disabled:bg-bg-tertiary disabled:text-text-muted',
  'aria-[invalid=true]:border-error-500 aria-[invalid=true]:focus:ring-error-500/20',
].join(' ')
