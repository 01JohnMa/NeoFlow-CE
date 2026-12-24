import { FileDiff, FileSearch, ListChecks, Scissors, Tags, TextCursorInput } from 'lucide-react'

/** 已经上线的能力，按处理顺序排。导航和首页都照着这份列，新能力只在这里加。 */
export const CAPABILITIES = [
  { name: '解析', href: '/parse', icon: FileSearch, summary: '把 PDF、Word、图片和表格转成能搜索、能复制的文字和表格。' },
  { name: '抽取', href: '/extract', icon: TextCursorInput, summary: '按模板从文档里取出要的字段，每个值都能点回原文。' },
  { name: '分类', href: '/classify', icon: Tags, summary: '把文档归到你定的类别里，并说明依据哪一页。' },
  { name: '拆分', href: '/split', icon: Scissors, summary: '把扫在一起的一叠文件按页切开，分清每份是什么。' },
  { name: '审核', href: '/review', icon: ListChecks, summary: '按你列的审核点逐条检查，不符合的地方能点回原文。' },
  { name: '比对', href: '/compare', icon: FileDiff, summary: '两份文档逐字比，改了哪里一处处列出来。' },
]
