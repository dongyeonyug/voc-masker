// Fetch first so a server/validation error never navigates away from the current job.
export async function downloadFile(url, name) {
  const response = await fetch(url).catch(() => {
    throw new Error(
      '서버에 연결하지 못했습니다. 프로그램이 켜져 있는지 확인한 뒤 다시 시도해 주세요.',
    )
  })
  if (!response.ok) {
    const error = await response.json().catch(() => ({}))
    throw new Error(
      typeof error.detail === 'string'
        ? error.detail
        : `파일 응답 오류 (${response.status})`,
    )
  }
  const blob = await response.blob()
  if (!blob.size) throw new Error('빈 파일을 받았습니다. 다시 시도해 주세요.')
  const href = URL.createObjectURL(blob),
    link = document.createElement('a')
  try {
    link.href = href
    link.download = name
    document.body.appendChild(link)
    link.click()
  } finally {
    link.remove()
    setTimeout(() => URL.revokeObjectURL(href), 1000)
  }
}
