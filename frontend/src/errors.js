// FastAPI sends `detail` as a string, or as a list of validation errors.
export function errorMessage(data) {
  const detail = data?.detail
  const text = typeof detail === 'string' ? detail : detail?.map?.((x) => x.msg).join(' · ')
  return text || '요청을 처리하지 못했습니다.'
}
