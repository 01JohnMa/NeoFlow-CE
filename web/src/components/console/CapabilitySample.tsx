import { cn } from '@/lib/utils'

/** 首页能力卡上的示意图：画的是虚构的文件和这项能力给出的东西，连线指出从哪来。 */

const TABLE = [['品名', '数量', '单价'], ['办公桌', '10', '800.00'], ['办公椅', '10', '220.00']]
const COLUMNS = [44, 112, 156]

/** 从原件上的一处连到右边对应的一行。 */
function Link({ from, to, down, className }: { from: [number, number]; to: [number, number]; /** 从上往下连。 */ down?: boolean; className: string }) {
  const [x1, y1] = from
  const [x2, y2] = to
  const bend = down ? `${x1} ${(y1 + y2) / 2} ${x2} ${(y1 + y2) / 2}` : `${(x1 + x2) / 2} ${y1} ${(x1 + x2) / 2} ${y2}`
  return (
    <g className={className}>
      <path d={`M${x1} ${y1}C${bend} ${x2} ${y2}`} fill="none" stroke="currentColor" />
      <circle cx={from[0]} cy={from[1]} r="2" fill="currentColor" />
      <circle cx={to[0]} cy={to[1]} r="2" fill="currentColor" />
    </g>
  )
}

/** marks 画在字的下面，像荧光笔。 */
function Sheet({ marks }: { marks: { x: number; y: number; width: number; height: number; className: string }[] }) {
  return (
    <>
      <rect x="28" y="20" width="190" height="200" className="fill-bg-card stroke-border-default" />
      {marks.map((mark) => <rect key={mark.y} rx="2" {...mark} />)}
      <g className="fill-text-primary" fontSize="11">
        <text x="40" y="45" fontSize="13" fontWeight="600">采购合同</text>
        <text x="40" y="66" className="fill-text-secondary">甲方向乙方采购办公家具：</text>
        {TABLE.map((row, index) => (
          <g key={row[0]} className={cn(index === 0 && 'fill-text-muted')}>
            {row.map((cell, column) => <text key={cell} x={COLUMNS[column]} y={90 + index * 18}>{cell}</text>)}
            <line x1="40" x2="206" y1={96 + index * 18} y2={96 + index * 18} className="stroke-border-default" />
          </g>
        ))}
        <text x="40" y="154" className="fill-text-secondary">合同总价</text>
        <text x="100" y="154">10,200.00 元</text>
        <text x="40" y="174" className="fill-text-secondary">签订日期</text>
        <text x="100" y="174">2026-12-01</text>
      </g>
    </>
  )
}

const BLOCK = 'fill-primary-50 stroke-primary-300'

function ParseSample() {
  return (
    <>
      <Sheet marks={[
        { x: 34, y: 29, width: 68, height: 23, className: BLOCK },
        { x: 34, y: 76, width: 178, height: 60, className: BLOCK },
      ]} />
      <Link from={[102, 41]} to={[284, 46]} className="text-primary-400" />
      <Link from={[212, 106]} to={[284, 106]} className="text-primary-400" />
      <g className="fill-text-primary font-mono" fontSize="11">
        <text x="298" y="50" fontWeight="600"># 采购合同</text>
        <text x="298" y="74" className="fill-text-secondary">甲方向乙方采购办公家具：</text>
        {TABLE.map((row, index) => (
          <text key={row[0]} y={98 + index * 18}>
            <tspan x="298">| {row[0]}</tspan><tspan x="356">| {row[1]}</tspan><tspan x="402">| {row[2]}</tspan><tspan x="466">|</tspan>
          </text>
        ))}
        <text x="298" y="160" className="fill-text-secondary">合同总价 10,200.00 元</text>
        <text x="298" y="178" className="fill-text-secondary">签订日期 2026-12-01</text>
      </g>
    </>
  )
}

const FIELDS = [
  { name: '合同总价', value: '10,200.00 元', y: 84 },
  { name: '签订日期', value: '2026-12-01', y: 124 },
]

function ExtractSample() {
  return (
    <>
      <Sheet marks={[
        { x: 96, y: 142, width: 80, height: 16, className: 'fill-evidence' },
        { x: 96, y: 162, width: 72, height: 16, className: 'fill-evidence' },
      ]} />
      <Link from={[176, 150]} to={[284, 80]} className="text-evidence-strong" />
      <Link from={[168, 170]} to={[284, 120]} className="text-evidence-strong" />
      {FIELDS.map(({ name, value, y }) => (
        <g key={name} fontSize="12">
          <text x="298" y={y} className="fill-text-muted">{name}</text>
          <text x="376" y={y} className="fill-text-primary" fontWeight="600">{value}</text>
          <text x="532" y={y} textAnchor="end" fontSize="11" className="fill-text-muted">第 1 页</text>
          <line x1="298" x2="532" y1={y + 14} y2={y + 14} className="stroke-border-default" />
        </g>
      ))}
    </>
  )
}

const SCANS = [
  { title: '采购合同', category: '采购合同', y: 14 },
  { title: '增值税发票', category: '发票', y: 74 },
  { title: '验收单', category: '验收单', y: 134 },
]

/** 左边三份文件，右边类别清单，一份对一个。 */
function ClassifySample() {
  return (
    <>
      {SCANS.map(({ title, category, y }) => (
        <g key={title} fontSize="11">
          <rect x="28" y={y} width="150" height="50" className="fill-bg-card stroke-border-default" />
          <text x="40" y={y + 19} className="fill-text-primary" fontWeight="600">{title}</text>
          <line x1="40" x2="164" y1={y + 30} y2={y + 30} className="stroke-border-default" />
          <line x1="40" x2="132" y1={y + 40} y2={y + 40} className="stroke-border-default" />
          <Link from={[178, y + 25]} to={[284, y + 25]} className="text-primary-400" />
          <text x="298" y={y + 29} fontSize="12" className="fill-text-primary" fontWeight="600">{category}</text>
          <line x1="298" x2="532" y1={y + 43} y2={y + 43} className="stroke-border-default" />
        </g>
      ))}
    </>
  )
}

const PAGE_X = [84, 164, 244, 396]
const GROUPS = [
  { name: '采购合同', pages: '第 1–3 页', x: 196, from: [116, 196, 276] },
  { name: '发票', pages: '第 4 页', x: 428, from: [428] },
]

/** 一排扫描页，虚线处切开，下面两组各是一份文件。 */
function SplitSample() {
  return (
    <>
      {PAGE_X.map((x, index) => (
        <g key={x}>
          <rect x={x} y="18" width="64" height="84" className="fill-bg-card stroke-border-default" />
          {[34, 50, 62, 74].map((y) => <line key={y} x1={x + 10} x2={x + (y === 34 ? 40 : 54)} y1={y} y2={y} className={y === 34 ? 'stroke-text-secondary' : 'stroke-border-default'} />)}
          <text x={x + 32} y="94" textAnchor="middle" fontSize="11" className="fill-text-muted">{index + 1}</text>
        </g>
      ))}
      <line x1="352" x2="352" y1="8" y2="116" strokeDasharray="4 4" className="stroke-border-strong" />
      {GROUPS.map(({ name, pages, x, from }) => (
        <g key={name}>
          {from.map((start) => <Link key={start} from={[start, 102]} to={[x, 144]} down className="text-primary-400" />)}
          <text x={x} y="164" textAnchor="middle" fontSize="12" fontWeight="600" className="fill-text-primary">{name}</text>
          <text x={x} y="182" textAnchor="middle" fontSize="11" className="fill-text-muted">{pages}</text>
        </g>
      ))}
    </>
  )
}

const CHECKS = [
  { name: '明细合计等于总价', status: '符合', tone: 'fill-text-secondary', y: 60 },
  { name: '写明签订日期', status: '符合', tone: 'fill-text-secondary', y: 104 },
  { name: '写明交货期限', status: '没提到', tone: 'fill-warning-600', y: 148 },
]

/** 左边原件，右边审核点逐条给结论，有依据的连回原文。 */
function ReviewSample() {
  return (
    <>
      <Sheet marks={[
        { x: 96, y: 142, width: 80, height: 16, className: 'fill-evidence' },
        { x: 96, y: 162, width: 72, height: 16, className: 'fill-evidence' },
      ]} />
      <Link from={[176, 150]} to={[284, 56]} className="text-evidence-strong" />
      <Link from={[168, 170]} to={[284, 100]} className="text-evidence-strong" />
      {CHECKS.map(({ name, status, tone, y }) => (
        <g key={name} fontSize="12">
          <text x="298" y={y} className="fill-text-primary">{name}</text>
          <text x="532" y={y} textAnchor="end" fontWeight="600" className={tone}>{status}</text>
          <line x1="298" x2="532" y1={y + 14} y2={y + 14} className="stroke-border-default" />
        </g>
      ))}
    </>
  )
}

const VERSIONS = [
  { x: 28, title: '原来的', term: '10 天' },
  { x: 342, title: '新的', term: '30 天' },
]

/** 左右两版文件，改过的地方标出来连在一起。 */
function CompareSample() {
  return (
    <>
      {VERSIONS.map(({ x, title, term }) => (
        <g key={title} fontSize="11">
          <rect x={x} y="20" width="190" height="200" className="fill-bg-card stroke-border-default" />
          <text x={x + 12} y="45" fontSize="13" fontWeight="600" className="fill-text-primary">采购合同（{title}）</text>
          <text x={x + 12} y="72" className="fill-text-secondary">甲方向乙方采购办公家具。</text>
          <text x={x + 12} y="94" className="fill-text-secondary">交货期限</text>
          <rect x={x + 10} y="100" width="42" height="17" rx="2" className="fill-evidence" />
          <text x={x + 16} y="112" className="fill-text-primary" fontWeight="600">{term}</text>
          {[134, 154, 174].map((y) => <line key={y} x1={x + 12} x2={x + (y === 174 ? 120 : 176)} y1={y} y2={y} className="stroke-border-default" />)}
        </g>
      ))}
      <Link from={[80, 108]} to={[352, 108]} className="text-evidence-strong" />
      <text x="280" y="98" textAnchor="middle" fontSize="12" fontWeight="600" className="fill-text-primary">修改</text>
    </>
  )
}

const SAMPLES: Record<string, () => JSX.Element> = { '/parse': ParseSample, '/extract': ExtractSample, '/classify': ClassifySample, '/split': SplitSample, '/review': ReviewSample, '/compare': CompareSample }

/** 按能力的地址取图；还没画图的能力上面留白。 */
export function CapabilitySample({ href }: { href: string }) {
  const Sample = SAMPLES[href]
  return Sample ? <svg viewBox="0 0 560 196" className="h-full w-full"><Sample /></svg> : null
}
