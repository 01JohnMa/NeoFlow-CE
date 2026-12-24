export interface ParseSnippetInput {
  parseMode: 'pipeline' | 'vlm'
  language: string
  enableFormula: boolean
  enableTable: boolean
  removeWatermark: boolean
  watermarkKeywords: string
  targetPages: string
}

export interface ExtractSnippetInput {
  templateCode: string
}

function formLines(fields: Record<string, string>): string {
  return Object.entries(fields)
    .filter(([, value]) => value !== '')
    .map(([key, value]) => `  -F '${key}=${value.replace(/'/g, `'\\''`)}'`)
    .join(' \\\n')
}

export function parseCallSnippets(input: ParseSnippetInput): { curl: string; python: string; typescript: string } {
  const fields: Record<string, string> = {
    parse_mode: input.parseMode,
    language: input.language,
    enable_formula: String(input.enableFormula),
    enable_table: String(input.enableTable),
    remove_watermark: String(input.removeWatermark),
  }
  if (input.removeWatermark && input.watermarkKeywords.trim()) fields.watermark_keywords = input.watermarkKeywords.trim()
  if (input.targetPages.trim()) fields.target_pages = input.targetPages.trim()

  const curl = [
    'curl -X POST "$NEOFLOW_API/api/v1/parse-jobs" \\',
    '  -H "Authorization: Bearer $NEOFLOW_TOKEN" \\',
    '  -F "files=@./document.pdf"',
    formLines(fields) ? ` \\\n${formLines(fields)}` : '',
  ].join('')

  const python = [
    'import os, requests',
    'files = {"files": open("document.pdf", "rb")}',
    `data = ${JSON.stringify(fields, null, 2)}`,
    'response = requests.post(',
    '    os.environ["NEOFLOW_API"] + "/api/v1/parse-jobs",',
    '    headers={"Authorization": "Bearer " + os.environ["NEOFLOW_TOKEN"]},',
    '    files=files, data=data, timeout=120,',
    ')',
    'response.raise_for_status()',
    'print(response.json())',
  ].join('\n')

  const typescript = [
    'const body = new FormData()',
    'body.append("files", new Blob([await file.arrayBuffer()]), file.name)',
    ...Object.entries(fields).map(([key, value]) => `body.append(${JSON.stringify(key)}, ${JSON.stringify(value)})`),
    'const response = await fetch(`${process.env.NEOFLOW_API}/api/v1/parse-jobs`, {',
    '  method: "POST",',
    '  headers: { Authorization: `Bearer ${process.env.NEOFLOW_TOKEN}` },',
    '  body,',
    '})',
    'if (!response.ok) throw new Error(await response.text())',
    'console.log(await response.json())',
  ].join('\n')

  return { curl, python, typescript }
}

export function extractCallSnippets(input: ExtractSnippetInput): { curl: string; python: string; typescript: string } {
  const code = input.templateCode.trim()
  const curl = [
    'curl -X POST "$NEOFLOW_API/api/v1/extract-jobs" \\',
    '  -H "Authorization: Bearer $NEOFLOW_TOKEN" \\',
    '  -F "files=@./document.pdf" \\',
    `  -F 'template_code=${code.replace(/'/g, `'\\''`)}'`,
  ].join('\n')
  const python = [
    'import os, requests',
    'response = requests.post(',
    '    os.environ["NEOFLOW_API"] + "/api/v1/extract-jobs",',
    '    headers={"Authorization": "Bearer " + os.environ["NEOFLOW_TOKEN"]},',
    '    files={"files": open("document.pdf", "rb")},',
    `    data={"template_code": ${JSON.stringify(code)}},`,
    '    timeout=120,',
    ')',
    'response.raise_for_status()',
    'print(response.json())',
  ].join('\n')
  const typescript = [
    'const body = new FormData()',
    'body.append("files", new Blob([await file.arrayBuffer()]), file.name)',
    `body.append("template_code", ${JSON.stringify(code)})`,
    'const response = await fetch(`${process.env.NEOFLOW_API}/api/v1/extract-jobs`, {',
    '  method: "POST",',
    '  headers: { Authorization: `Bearer ${process.env.NEOFLOW_TOKEN}` },',
    '  body,',
    '})',
    'if (!response.ok) throw new Error(await response.text())',
    'console.log(await response.json())',
  ].join('\n')
  return { curl, python, typescript }
}

/** 分类和拆分的提交：字段和页面上实际发出的一样。 */
export function sortCallSnippets(kind: 'classify' | 'split', fields: Record<string, string>): { curl: string; python: string; typescript: string } {
  const path = `/api/v1/${kind}-jobs`
  // --form-string：值以 @ 或 < 开头时，-F 会当成读文件
  const curl = [
    `curl -X POST "$NEOFLOW_API${path}" \\`,
    '  -H "Authorization: Bearer $NEOFLOW_TOKEN" \\',
    '  -F "files=@./document.pdf" \\',
    Object.entries(fields).map(([key, value]) => `  --form-string '${key}=${value.replace(/'/g, `'\\''`)}'`).join(' \\\n'),
  ].join('\n')
  const python = [
    'import os, requests',
    `data = ${JSON.stringify(fields, null, 2)}`,
    'response = requests.post(',
    `    os.environ["NEOFLOW_API"] + "${path}",`,
    '    headers={"Authorization": "Bearer " + os.environ["NEOFLOW_TOKEN"]},',
    '    files={"files": open("document.pdf", "rb")},',
    '    data=data, timeout=120,',
    ')',
    'response.raise_for_status()',
    'print(response.json())',
  ].join('\n')
  const typescript = [
    'const body = new FormData()',
    'body.append("files", new Blob([await file.arrayBuffer()]), file.name)',
    ...Object.entries(fields).map(([key, value]) => `body.append(${JSON.stringify(key)}, ${JSON.stringify(value)})`),
    `const response = await fetch(\`\${process.env.NEOFLOW_API}${path}\`, {`,
    '  method: "POST",',
    '  headers: { Authorization: `Bearer ${process.env.NEOFLOW_TOKEN}` },',
    '  body,',
    '})',
    'if (!response.ok) throw new Error(await response.text())',
    'console.log(await response.json())',
  ].join('\n')
  return { curl, python, typescript }
}

/** 审核的提交：几份文件一起交，每个文件是一份文档。 */
export function reviewCallSnippets(fields: Record<string, string>, count: number): { curl: string; python: string; typescript: string } {
  const path = '/api/v1/review-jobs'
  const names = count > 1 ? Array.from({ length: count }, (_, index) => `document${index + 1}.pdf`) : ['document.pdf']
  // --form-string：值以 @ 或 < 开头时，-F 会当成读文件
  const curl = [
    `curl -X POST "$NEOFLOW_API${path}" \\`,
    '  -H "Authorization: Bearer $NEOFLOW_TOKEN" \\',
    ...names.map((name) => `  -F "files=@./${name}" \\`),
    Object.entries(fields).map(([key, value]) => `  --form-string '${key}=${value.replace(/'/g, `'\\''`)}'`).join(' \\\n'),
  ].join('\n')
  const python = [
    'import os, requests',
    `data = ${JSON.stringify(fields, null, 2)}`,
    `files = [("files", open(name, "rb")) for name in ${JSON.stringify(names)}]`,
    'response = requests.post(',
    `    os.environ["NEOFLOW_API"] + "${path}",`,
    '    headers={"Authorization": "Bearer " + os.environ["NEOFLOW_TOKEN"]},',
    '    files=files, data=data, timeout=120,',
    ')',
    'response.raise_for_status()',
    'print(response.json())',
  ].join('\n')
  const typescript = [
    'const body = new FormData()',
    '// 每个文件是一份文档，顺序和 labels 对应',
    'for (const file of files) body.append("files", file, file.name)',
    ...Object.entries(fields).map(([key, value]) => `body.append(${JSON.stringify(key)}, ${JSON.stringify(value)})`),
    `const response = await fetch(\`\${process.env.NEOFLOW_API}${path}\`, {`,
    '  method: "POST",',
    '  headers: { Authorization: `Bearer ${process.env.NEOFLOW_TOKEN}` },',
    '  body,',
    '})',
    'if (!response.ok) throw new Error(await response.text())',
    'console.log(await response.json())',
  ].join('\n')
  return { curl, python, typescript }
}

/** 比对的提交：正好两份文件，先原来的、后新的。 */
export function compareCallSnippets(): { curl: string; python: string; typescript: string } {
  const path = '/api/v1/compare-jobs'
  const curl = [
    `curl -X POST "$NEOFLOW_API${path}" \\`,
    '  -H "Authorization: Bearer $NEOFLOW_TOKEN" \\',
    '  -F "files=@./before.pdf" \\',
    '  -F "files=@./after.pdf"',
  ].join('\n')
  const python = [
    'import os, requests',
    '# 顺序就是先后：原来的、新的',
    'files = [("files", open(name, "rb")) for name in ["before.pdf", "after.pdf"]]',
    'response = requests.post(',
    `    os.environ["NEOFLOW_API"] + "${path}",`,
    '    headers={"Authorization": "Bearer " + os.environ["NEOFLOW_TOKEN"]},',
    '    files=files, timeout=120,',
    ')',
    'response.raise_for_status()',
    'print(response.json())',
  ].join('\n')
  const typescript = [
    'const body = new FormData()',
    '// 顺序就是先后：原来的、新的',
    'body.append("files", before, before.name)',
    'body.append("files", after, after.name)',
    `const response = await fetch(\`\${process.env.NEOFLOW_API}${path}\`, {`,
    '  method: "POST",',
    '  headers: { Authorization: `Bearer ${process.env.NEOFLOW_TOKEN}` },',
    '  body,',
    '})',
    'if (!response.ok) throw new Error(await response.text())',
    'console.log(await response.json())',
  ].join('\n')
  return { curl, python, typescript }
}
