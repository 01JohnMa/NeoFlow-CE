import type { ReactNode } from 'react'
import { SplitView, type Pane } from '@/components/document/SplitView'
import { Tabs } from '@/components/ui/tabs'

export type WorkspaceTab = 'build' | 'results' | 'code'

const TABS = [{ value: 'build', label: '设置' }, { value: 'results', label: '结果' }, { value: 'code', label: '调用代码' }] as const

/** 解析页和抽取页共用的骨架：左边一直是文件和原件，右边分设置、结果、调用代码。 */
export function Workspace({ id, tab, onTabChange, build, footer, results, source, pane, onPaneChange, code, sideClassName }: {
  id: string
  tab: WorkspaceTab
  onTabChange: (tab: WorkspaceTab) => void
  build: ReactNode
  /** 设置页底部的提交区，内容再长也看得见。 */
  footer: ReactNode
  results: ReactNode
  source: ReactNode
  pane: Pane
  onPaneChange: (pane: Pane) => void
  code: ReactNode
  /** 右栏要别的宽度时给。 */
  sideClassName?: string
}) {
  return (
    <SplitView labels={['文件', '设置和结果']} pane={pane} onPaneChange={onPaneChange} source={source} contentClassName={sideClassName}>
      <Tabs id={id} label="设置与结果" className="shrink-0 px-5" options={TABS} value={tab} onChange={onTabChange} />
      <div role="tabpanel" id={`${id}-panel-${tab}`} aria-labelledby={`${id}-tab-${tab}`} className="flex min-h-0 flex-1 flex-col">
        {tab === 'build' && (
          <>
            <div className="min-h-0 flex-1 space-y-8 overflow-auto p-5">{build}</div>
            <div className="flex flex-wrap items-center gap-3 border-t border-border-default px-5 py-3">{footer}</div>
          </>
        )}
        {tab === 'results' && results}
        {tab === 'code' && code}
      </div>
    </SplitView>
  )
}
