import { beforeEach, vi } from 'vitest'
import { resetPageState } from '@/utils/pageState'
import { useDraftStore } from '@/stores/draftStore'
import { useToastStore } from '@/stores/toastStore'

export const MOCK_ANTI_PROJECTS = [
  { name: 'demo', display_name: 'Demo project', path: 'D:/demo' },
  { name: 'other', display_name: 'Other project', path: 'D:/other' },
]

export function installAntiChatTestReset(): void {
  beforeEach(() => {
    localStorage.clear()
    resetPageState()
    useDraftStore.setState(useDraftStore.getInitialState(), true)
    useToastStore.setState({ items: [] })
  })
}

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      projects: async () => ({
        items: MOCK_ANTI_PROJECTS.map(project => ({ ...project }))
      }),
    },
  }
})
vi.mock('@/runtime/runtimeConfig', () => ({
  resolveApiUrl: (path: string) => path,
  getRuntimeConfig: () => ({ apiOrigin: '' }),
}))
