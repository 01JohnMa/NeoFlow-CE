import { useState, type ReactNode } from 'react'
import { FileSearch, MoreHorizontal, Pencil, Trash2 } from 'lucide-react'
import { usePageChrome } from '@/components/layout/pageChrome'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Checkbox, Radio } from '@/components/ui/checkbox'
import { DescriptionList } from '@/components/ui/description-list'
import { Dialog } from '@/components/ui/dialog'
import { EmptyState, RowsSkeleton } from '@/components/ui/empty-state'
import { EntryCard } from '@/components/ui/entry-card'
import { EvidenceValue, PageChip } from '@/components/ui/evidence'
import { Field } from '@/components/ui/field'
import { FileDrop } from '@/components/ui/file-drop'
import { Input, SearchInput } from '@/components/ui/input'
import { Logo, LogoMark } from '@/components/ui/logo'
import { Menu } from '@/components/ui/menu'
import { Modal } from '@/components/ui/modal'
import { Notice } from '@/components/ui/notice'
import { Pagination } from '@/components/ui/pagination'
import { Panel, SectionTitle } from '@/components/ui/panel'
import { Select } from '@/components/ui/select'
import { Steps } from '@/components/ui/steps'
import { StatusBadge } from '@/components/ui/status-badge'
import { Table, TD, TH, THead, TR } from '@/components/ui/table'
import { Segmented, Tabs } from '@/components/ui/tabs'
import { Textarea } from '@/components/ui/textarea'
import { toast } from '@/components/ui/toastStore'
import { SelectionBar, Toolbar } from '@/components/ui/toolbar'
import { Tooltip } from '@/components/ui/tooltip'

const CRUMBS = [{ label: '组件库' }]
const COLORS = [
  { name: '墨色', use: '标题和正文', className: 'bg-text-primary' },
  { name: '品牌绿', use: '主操作、链接、选中', className: 'bg-primary-600' },
  { name: '荧光黄', use: '只标原文依据', className: 'bg-evidence' },
  { name: '红', use: '失败、删除', className: 'bg-error-500' },
  { name: '底色', use: '导航和分区', className: 'bg-bg-secondary' },
]
const TYPE = [
  { className: 'text-xl font-semibold', name: 'xl 26', use: '登录页一句话' },
  { className: 'text-lg font-semibold', name: 'lg 20', use: '页面标题' },
  { className: 'text-base font-semibold', name: 'base 16', use: '分区标题' },
  { className: 'text-sm', name: 'sm 14', use: '正文、控件、表格' },
  { className: 'text-xs text-text-muted', name: 'xs 12', use: '说明、表头' },
]
const OPTIONS = [{ value: 'a', label: '立项基本信息' }, { value: 'b', label: '合同要点' }, { value: 'c', label: '发票' }]

function Section({ title, rule, children }: { title: string; rule: string; children: ReactNode }) {
  return (
    <section className="grid gap-4 border-t border-border-default py-8 lg:grid-cols-[220px_minmax(0,1fr)]">
      <div>
        <h2 className="text-base font-semibold">{title}</h2>
        <p className="mt-1 text-sm text-text-secondary">{rule}</p>
      </div>
      <div className="min-w-0 space-y-5">{children}</div>
    </section>
  )
}

const Row = ({ children }: { children: ReactNode }) => <div className="flex flex-wrap items-center gap-3">{children}</div>

/** 组件库的活文档：改了组件先来这里看一眼。地址 /ui，不进导航。 */
export function UiGalleryPage() {
  usePageChrome('组件库', CRUMBS)
  const [option, setOption] = useState('a')
  const [tab, setTab] = useState('overview')
  const [segment, setSegment] = useState('all')
  const [checked, setChecked] = useState(true)
  const [page, setPage] = useState(2)
  const [open, setOpen] = useState<'dialog' | 'drawer' | 'confirm' | null>(null)
  return (
    <div className="max-w-5xl">
      <Section title="标志" rule="流进来的内容变成整齐的行。只用这一个颜色，不加阴影、不变形。">
        <Row><Logo size="lg" /><span className="w-6" /><Logo /><span className="w-6" /><Logo suffix="管理台" /></Row>
        <Row><LogoMark className="h-12 w-12" /><LogoMark className="h-8 w-8" /><LogoMark /><LogoMark className="h-4 w-4" /></Row>
      </Section>
      <Section title="颜色" rule="取自标志。黄色只表示原文依据，别处不用。">
        <div className="grid grid-cols-2 gap-4 sm:grid-cols-5">
          {COLORS.map((color) => <div key={color.name}><div className={`h-14 rounded-lg border border-border-default ${color.className}`} /><p className="mt-2 text-sm font-medium">{color.name}</p><p className="text-xs text-text-muted">{color.use}</p></div>)}
        </div>
      </Section>
      <Section title="文字" rule="只有五级字号，靠粗细和颜色分主次。">
        {TYPE.map((item) => <div key={item.name} className="flex items-baseline gap-6"><span className="w-20 shrink-0 text-xs text-text-muted">{item.name}</span><span className={item.className}>每个值，都能点回原文 2026</span><span className="ml-auto text-xs text-text-muted">{item.use}</span></div>)}
      </Section>
      <Section title="按钮" rule="一页只有一个主操作。写清按下去会发生什么。">
        <Row><Button>开始抽取</Button><Button variant="secondary">解析</Button><Button variant="ghost">取消</Button><Button variant="link">修改模板</Button><Button variant="destructive">删除</Button></Row>
        <Row><Button loading>提交中</Button><Button disabled>不可用</Button><Button size="sm" variant="secondary">小号</Button><Tooltip label="更多"><Button size="icon" variant="secondary" aria-label="更多"><MoreHorizontal className="h-4 w-4" /></Button></Tooltip></Row>
      </Section>
      <Section title="表单" rule="标签在上，说明在下；出错时说明换成错误。">
        <div className="grid gap-5 sm:grid-cols-2">
          <Field label="模板名称" required><Input placeholder="例如：立项基本信息" /></Field>
          <Field label="抽取模板" hint="只列出已发布的模板"><Select value={option} onChange={setOption} options={OPTIONS} /></Field>
          <Field label="邮箱" error="邮箱格式不对"><Input defaultValue="owner@" /></Field>
          <Field label="搜索"><SearchInput placeholder="搜索文件名" /></Field>
          <Field label="整体说明" className="sm:col-span-2"><Textarea placeholder="告诉模型这类文档是什么" /></Field>
        </div>
        <Row><Checkbox label="显示空列" checked={checked} onChange={(event) => setChecked(event.target.checked)} /><Radio name="r" label="快速" defaultChecked /><Radio name="r" label="高精度" /></Row>
        <FileDrop hint="PDF、Word 或图片，每个不超过 20 MB" onFiles={(files) => toast(`选了 ${files.length} 个文件`)} />
      </Section>
      <Section title="切换" rule="看同一对象的不同内容用标签页；换同一列表的范围用分段。">
        <Tabs label="模板内容" value={tab} onChange={setTab} options={[{ value: 'overview', label: '概览' }, { value: 'fields', label: '字段' }, { value: 'history', label: '修订' }]} />
        <Segmented label="任务类型" value={segment} onChange={setSegment} options={[{ value: 'all', label: '全部' }, { value: 'extract', label: '抽取' }, { value: 'parse', label: '解析' }]} />
      </Section>
      <Section title="依据" rule="NeoFlow 的核心：值能点回原文。黄色只出现在这里和原文页上。">
        <Table><tbody>
          <TR className="bg-evidence hover:bg-evidence"><TD muted>试验总设计例数</TD><TD main><EvidenceValue text="500" path="demo" onClick={() => toast('打开第 4 页')} /></TD><TD className="text-right"><PageChip page={4} onClick={() => toast('打开第 4 页')} /></TD></TR>
          <TR><TD muted>试验分期</TD><TD main><EvidenceValue text="III 期" path="demo2" onClick={() => toast('打开第 1 页')} /></TD><TD className="text-right"><PageChip page={1} onClick={() => toast('打开第 1 页')} /></TD></TR>
        </tbody></Table>
        <Steps label="示例" steps={['上传样例', '建议字段', '确认字段']} current={1} />
      </Section>
      <Section title="列表" rule="第一列是名字，点它进入详情；行内操作收进菜单。">
        <Toolbar><SearchInput className="w-56" placeholder="搜索文件名" /><Select aria-label="模板" className="w-40" value={option} onChange={setOption} options={OPTIONS} /></Toolbar>
        <SelectionBar count={2} unit="份" onClear={() => {}}><Button>抽取</Button><Button variant="secondary">删除</Button></SelectionBar>
        <Table>
          <THead><TH>文件名</TH><TH>状态</TH><TH>时间</TH><TH><span className="sr-only">操作</span></TH></THead>
          <tbody>
            {(['completed', 'processing', 'failed'] as const).map((status, index) => (
              <TR key={status} selected={index === 1}>
                <TD main><span className="block truncate">研究方案 {index + 1}.pdf</span></TD><TD><StatusBadge status={status} /></TD><TD muted>2026/12/22 17:14</TD>
                <TD><Menu label="操作" trigger={<MoreHorizontal className="h-4 w-4" />} items={[{ label: '重命名', icon: <Pencil className="h-4 w-4" /> }, null, { label: '删除', icon: <Trash2 className="h-4 w-4" />, destructive: true }]} /></TD>
              </TR>
            ))}
          </tbody>
        </Table>
        <Pagination page={page} pageSize={20} total={52} onChange={setPage} />
      </Section>
      <Section title="反馈" rule="完成是常态，不上色；失败和进行中才显眼。">
        <Row><StatusBadge status="completed" /><StatusBadge status="processing" /><StatusBadge status="failed" /><Badge>草稿</Badge><Badge tone="accent">已发布</Badge><Badge tone="warning">有未发布的修改</Badge></Row>
        <Notice>已提交 3 个解析任务。</Notice>
        <Notice tone="warning">“对照产品”返回 2 项，原文表格有 4 行，请核对是否有遗漏。</Notice>
        <Notice tone="error" action={<Button size="sm" variant="secondary">重试</Button>}>结果加载失败，请检查网络后重试。</Notice>
        <Row><Button variant="secondary" onClick={() => setOpen('dialog')}>弹窗</Button><Button variant="secondary" onClick={() => setOpen('drawer')}>抽屉</Button><Button variant="secondary" onClick={() => setOpen('confirm')}>确认框</Button><Button variant="secondary" onClick={() => toast('已复制')}>轻提示</Button></Row>
      </Section>
      <Section title="能力入口" rule="首页上每项能力一张，一样大，不突出哪一个。上面是示意图，整张卡都能点。">
        <div className="max-w-sm">
          <EntryCard to="/parse" icon={FileSearch} title="解析" summary="把文档转成能搜索、能复制的文字和表格。">
            <div className="p-4 text-xs text-text-muted">示意图</div>
          </EntryCard>
        </div>
      </Section>
      <Section title="容器" rule="分区靠底色和间距，不靠层层加框。">
        <Panel title="模板信息" action={<Button size="sm" variant="secondary">编辑</Button>}><DescriptionList items={[{ term: '字段', value: '46 个' }, { term: '结果形式', value: '每份文档一份结果' }]} /></Panel>
        <SectionTitle>空白与加载</SectionTitle>
        <EmptyState title="还没有文档" body="上传 PDF、Word 或图片，就可以按模板抽取字段。" action={<Button>上传文档</Button>} />
        <RowsSkeleton rows={3} />
      </Section>
      {open === 'dialog' && <Dialog title="重命名文档" onClose={() => setOpen(null)} footer={<Button onClick={() => setOpen(null)}>保存</Button>}><Field label="抽取模板"><Select value={option} onChange={setOption} options={OPTIONS} /></Field></Dialog>}
      {open === 'drawer' && <Dialog title="上传文档" side="right" onClose={() => setOpen(null)}><FileDrop onFiles={() => {}} /></Dialog>}
      <Modal open={open === 'confirm'} title="删除文档" message="删除后无法恢复。" confirmText="删除" destructive onClose={() => setOpen(null)} onConfirm={() => setOpen(null)} />
    </div>
  )
}
