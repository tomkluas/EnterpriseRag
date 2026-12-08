export function formatTraceDuration(milliseconds) {
  if (milliseconds == null) return '暂无记录'
  const seconds = milliseconds / 1000
  if (seconds > 0 && seconds < 0.01) return '< 0.01 秒'
  return `${seconds.toFixed(2)} 秒`
}
