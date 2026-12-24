import type { ReactElement } from 'react'
import { Tooltip as Base } from '@base-ui/react/tooltip'

/** 给图标按钮补一句名称。必须看到的信息（例如按钮为什么点不了）直接写在页面上，不藏在这里。 */
export function Tooltip({ label, children }: { label: string; children: ReactElement }) {
  return (
    <Base.Root>
      <Base.Trigger render={children} />
      <Base.Portal>
        <Base.Positioner sideOffset={6} className="z-50">
          <Base.Popup className="max-w-64 rounded bg-text-primary px-2 py-1 text-xs text-bg-primary">{label}</Base.Popup>
        </Base.Positioner>
      </Base.Portal>
    </Base.Root>
  )
}
