import { Button } from '@/components/ui/button'
import { EmptyState } from '@/components/ui/empty-state'
import { Select } from '@/components/ui/select'

const STATUSES = [
  { value: '', label: '全部状态' },
  { value: 'queued', label: '排队中' },
  { value: 'processing', label: '处理中' },
  { value: 'completed', label: '已完成' },
  { value: 'failed', label: '失败' },
]

const RANGES = [
  { value: '', label: '全部时间' },
  { value: '1', label: '今天' },
  { value: '7', label: '近 7 日' },
  { value: '30', label: '近 30 日' },
]

interface FilterProps {
  value: string
  onChange: (value: string) => void
}

export const StatusFilter = (props: FilterProps) => <Select aria-label="状态" className="w-32" options={STATUSES} {...props} />

export const RangeFilter = (props: FilterProps) => <Select aria-label="时间" className="w-32" options={RANGES} {...props} />

/** 有筛选条件却没结果时用它，和“还什么都没有”区分开。 */
export function NoMatches({ onClear }: { onClear: () => void }) {
  return <EmptyState title="没有符合条件的记录" body="换个条件，或清除筛选看全部。" action={<Button variant="secondary" onClick={onClear}>清除筛选</Button>} />
}
