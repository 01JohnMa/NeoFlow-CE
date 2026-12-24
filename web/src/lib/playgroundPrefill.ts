/** Playground 深链预填参数：/parse?doc=、/extract?template=&doc=&doc=、/review?documents=a,b */
export interface PlaygroundPrefill {
  templateCode: string | null
  documentIds: string[]
}

/** documents= 里逗号分开的编号，最多取 10 个。 */
const listed = (params: URLSearchParams) => (params.get('documents') ?? '').split(',').filter((id) => id.trim()).slice(0, 10)

export function readPlaygroundPrefill(params: URLSearchParams): PlaygroundPrefill {
  return {
    templateCode: params.get('template')?.trim() || null,
    documentIds: [...new Set([...params.getAll('doc'), ...listed(params)].map((id) => id.trim()).filter(Boolean))],
  }
}
