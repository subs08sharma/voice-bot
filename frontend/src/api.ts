import type { Connection } from './types'

export async function request<T>(url: string, method = 'GET', body?: unknown, connection?: Connection): Promise<T> {
  const headers = new Headers()
  if (body !== undefined) headers.set('Content-Type', 'application/json')
  if (connection) headers.set('Authorization', `Bearer ${connection.capability}`)
  const result = await fetch(url, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) })
  const data = await result.json()
  if (!result.ok) {
    const detail = Array.isArray(data.detail)
      ? data.detail.map((entry: { msg: string }) => entry.msg).join('. ')
      : data.detail
    throw new Error(typeof detail === 'string' ? detail : 'The application could not complete the request.')
  }
  return data as T
}

export const sessionUrl = (connection: Connection) => `/api/sessions/${connection.session_id}`
